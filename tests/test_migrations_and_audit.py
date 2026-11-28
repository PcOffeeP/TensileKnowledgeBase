import hashlib
import json
import sqlite3

import pytest
from typer.testing import CliRunner

from tensile_kb.cli import app
from tensile_kb.config import (
    assert_writable_artifact_path,
    load_external_sources,
    load_extra_oa_paper_dirs,
)
from tensile_kb.db.connection import SCHEMA_VERSION, init_database, load_schema_sql, sqlite_session


def test_baseline_checksum(tmp_path):
    db = tmp_path / "kb.db"
    assert init_database(db) == init_database(db)
    with sqlite_session(db) as c:
        assert tuple(
            c.execute("SELECT version_id, ddl_sha256 FROM schema_migrations").fetchone()
        ) == (SCHEMA_VERSION, hashlib.sha256(load_schema_sql().encode()).hexdigest())
        c.execute("UPDATE schema_migrations SET ddl_sha256=?", ("0" * 64,))
    with pytest.raises(RuntimeError, match="checksum"):
        init_database(db)


@pytest.mark.parametrize("populated", [False, True])
def test_legacy(tmp_path, populated):
    db = tmp_path / "old.db"
    with sqlite_session(db) as c:
        c.executescript(
            """
            CREATE TABLE schema_migrations(version_id TEXT PRIMARY KEY, applied_at TEXT);
            CREATE TABLE datasets(dataset_id TEXT PRIMARY KEY);
            CREATE TABLE child_records(
                record_id TEXT PRIMARY KEY,
                dataset_id TEXT NOT NULL REFERENCES datasets(dataset_id) ON DELETE RESTRICT
            );
            INSERT INTO schema_migrations VALUES ('0001_initial_core', '2026-11-28T00:00:00Z');
            """
        )
        if populated:
            c.execute("INSERT INTO datasets VALUES ('d1')")
            c.execute("INSERT INTO child_records VALUES ('r1', 'd1')")
    if populated:
        with pytest.raises(RuntimeError, match="manual"):
            init_database(db)
        with sqlite_session(db, readonly=True) as c:
            assert c.execute("SELECT record_id FROM child_records").fetchone()[0] == "r1"
    else:
        tables = init_database(db)
        assert "child_records" not in tables
        assert "experiment_records" in tables


def test_backup_and_rollback(tmp_path):
    db = tmp_path / "kb.db"
    init_database(db)
    with sqlite_session(db) as c:
        c.execute(
            "INSERT INTO kg_entities(entity_id,category,canonical_name) VALUES ('a','curve_feature','a')"
        )
    (tmp_path / f"{SCHEMA_VERSION}.sql").write_text(load_schema_sql())
    script = tmp_path / "0002_test.sql"
    script.write_text("CREATE TABLE extra(x);")
    assert "extra" in init_database(db, migrations_dir=tmp_path)
    with sqlite_session(db, readonly=True) as c:
        assert (
            c.execute(
                "SELECT ddl_sha256 FROM schema_migrations WHERE version_id='0002_test'"
            ).fetchone()[0]
            == hashlib.sha256(script.read_bytes()).hexdigest()
        )
    (backup,) = tmp_path.glob("kb.db.bak.*")
    with sqlite_session(backup, readonly=True) as c:
        assert c.execute("SELECT entity_id FROM kg_entities").fetchone()[0] == "a"
        assert not c.execute("SELECT name FROM sqlite_master WHERE name='extra'").fetchall()
    backup.unlink()
    (tmp_path / "0003_bad.sql").write_text("CREATE TABLE partial(x); INVALID;")
    with pytest.raises(sqlite3.Error):
        init_database(db, migrations_dir=tmp_path)
    with sqlite_session(db, readonly=True) as c:
        assert not c.execute("SELECT name FROM sqlite_master WHERE name='partial'").fetchall()


def test_audit_readonly(tmp_path):
    db = tmp_path / "kb.db"
    runner = CliRunner()
    args = ["audit", "--strict", "--db", str(db)]
    assert runner.invoke(app, args).exit_code == 1
    init_database(db)
    db.chmod(0o444)
    tmp_path.chmod(0o555)
    try:
        result = runner.invoke(app, args)
        assert result.exit_code == 0, result.output
        assert list(tmp_path.iterdir()) == [db]
    finally:
        tmp_path.chmod(0o755)
        db.chmod(0o644)


@pytest.fixture
def populated_db(tmp_path):
    db = tmp_path / "records.db"
    init_database(db)
    with sqlite_session(db) as c:
        c.executescript("""
            INSERT INTO datasets(dataset_id,name,data_modality,origin) VALUES
                ('d','curves','public_curve_only','public_dataset'),
                ('s','scalars','scalar_table','public_dataset');
            INSERT INTO ingest_batches(batch_id,dataset_id,importer_version,status) VALUES
                ('b','d','1','succeeded'), ('bs','s','1','succeeded');
            INSERT INTO experiment_records(record_id,dataset_id,batch_id,source_record_id,
                data_modality,origin,material_class,strain_method)
                VALUES ('r','d','b','sample','public_curve_only','public_dataset','metal','dic_2d');
        """)
        yield c


def test_preserve_verdict_history(populated_db):
    c = populated_db
    verdict = """INSERT INTO validity_reviews(review_id,record_id,entry_kind,human_verdict,reviewer,rationale)
        VALUES (?,'r','human_verdict','valid','reviewer','checked')"""
    for key in ["first", "second"]:
        c.execute(verdict, (key,))
    for statement in [
        "DELETE FROM experiment_records WHERE record_id='r'",
        "INSERT OR REPLACE INTO experiment_records SELECT * FROM experiment_records",
    ]:
        with pytest.raises(sqlite3.IntegrityError):
            c.execute(statement)
    c.execute("""INSERT INTO experiment_records SELECT * FROM experiment_records WHERE true
              ON CONFLICT(record_id) DO UPDATE SET material_grade='updated'""")
    assert [
        r[0] for r in c.execute("SELECT review_id FROM validity_reviews ORDER BY review_id")
    ] == ["first", "second"]

    flag = """INSERT INTO validity_reviews(review_id,record_id,entry_kind,flag_code,rule_version,rationale)
              VALUES (?,'r','auto_flag','clamping_slip',?,'check grip')"""
    with pytest.raises(sqlite3.IntegrityError):
        c.execute(flag, ("blank", " "))
    c.execute(flag, ("flag", "v1"))
    with pytest.raises(sqlite3.IntegrityError):
        c.execute(flag, ("duplicate", "v1"))
    c.execute(flag, ("new_rule", "v2"))


def test_curve_evidence(populated_db):
    c = populated_db
    c.execute(
        """INSERT INTO curve_records(curve_id,record_id,data_modality,source_file_rel,
             file_sha256,point_count,stress_convention,strain_method,extractor_version)
             VALUES ('c','r','public_curve_only','a.csv',?,5,'engineering','dic_2d','1')""",
        ("a" * 64,),
    )
    assert tuple(c.execute("SELECT rule_status,load_drop_count FROM curve_records").fetchone()) == (
        "extracted_descriptive",
        None,
    )
    for update in [
        "linear_slope_mpa=1",
        "max_drop_ratio=0.1",
        "load_drop_count=0,max_drop_ratio=0",
        "normalized_channels_path='a'",
        "slope_point_count=1",
    ]:
        with pytest.raises(sqlite3.IntegrityError):
            c.execute(f"UPDATE curve_records SET {update}")
    c.execute(
        """UPDATE curve_records SET normalized_channels_path='a', normalized_channels_sha256=?,
              linear_slope_mpa=1, linear_r2=1, slope_point_count=2, slope_strain_range_json='[0,1]',
              load_drop_count=0""",
        ("b" * 64,),
    )
    assert c.execute("SELECT load_drop_count FROM curve_records").fetchone()[0] == 0


def test_scalar_provenance(populated_db):
    sql = """INSERT INTO scalar_benchmarks(benchmark_id,dataset_id,batch_id,source_row_id,material_class,
             process_params_json,reported_metrics_json,raw_row_json)
             VALUES ('bench','s','bs','1','metal','{}','{}',?)"""
    for bad in [None, "   "]:
        with pytest.raises(sqlite3.IntegrityError):
            populated_db.execute(sql, (bad,))
    populated_db.execute(sql, ('{"id":1}',))


def test_source_review_provenance(populated_db):
    c = populated_db
    c.execute("""INSERT INTO knowledge_sources(source_id,source_kind,title,doi)
                 VALUES ('source','oa_paper','Title','doi')""")
    for update in [
        "review_status='human_approved', reviewer=' '",
        "review_status='human_approved', reviewer='a', reviewed_at=' '",
        "fulltext_allowed=1, license_note=' '",
        "year=22",
    ]:
        with pytest.raises(sqlite3.IntegrityError):
            c.execute(f"UPDATE knowledge_sources SET {update}")
    c.execute("""UPDATE knowledge_sources SET review_status='human_approved', reviewer='r',
              reviewed_at='today',fulltext_allowed=1,license_note='CC0',year=2022""")


@pytest.mark.parametrize("kind", ["db", "normalized_channels", "index", "report", "results"])
def test_artifact_guard(tmp_path, kind):
    root = tmp_path / "project"
    (root / "config").mkdir(parents=True)
    (root / "config/sources.local.yaml").write_text(
        'external_sources:\n  oa_papers_extra_dirs: ["var/read-only", "../archive"]\n'
    )
    assert load_extra_oa_paper_dirs(root) == [root / "var/read-only", tmp_path / "archive"]
    assert "oa_papers_extra_dirs" not in load_external_sources(root)
    allowed, other = ("docs/results", "var") if kind == "results" else ("var", "docs/results")
    target = root / allowed / "file"
    assert assert_writable_artifact_path(target, kind=kind, project_root=root) == target
    for folder in [
        other,
        ".",
        "src",
        "data/standards",
        "../BlenderTensileVideo",
        "../archive",
        "var/read-only",
    ]:
        with pytest.raises(PermissionError):
            assert_writable_artifact_path(root / folder / "file", kind=kind, project_root=root)


def test_audit_violations_and_strict_binary(tmp_path, monkeypatch):
    (tmp_path / "pyproject.toml").write_text('[project]\nname="tensile-kb"')
    monkeypatch.chdir(tmp_path)
    db = tmp_path / "var/a.db"
    init_database(db)
    results = tmp_path / "docs/results"
    results.mkdir(parents=True)
    (results / "binary.bin").write_bytes(b"\xff")
    runner = CliRunner()
    args = ["audit", "--json", "--db", str(db)]
    assert runner.invoke(app, args).exit_code == 0
    assert runner.invoke(app, [*args, "--strict"]).exit_code == 1
    (results / "leak.txt").write_text("/Users/alice/secret")
    with sqlite_session(db) as c:
        c.executescript("""
            INSERT INTO datasets(dataset_id,name,data_modality,origin)
                VALUES ('d','pair','paired_self_test','real_experiment');
            INSERT INTO knowledge_sources(source_id,source_kind,title,doi) VALUES ('s','oa_paper','t','doi');
            INSERT INTO kg_entities(entity_id,category,canonical_name) VALUES ('e','curve_feature','slope');
            INSERT INTO kg_assertions(assertion_id,subject_id,predicate,object_id,assertion_kind,
                source_id,source_kind,evidence_locator,evidence_quote,review_status,reviewer)
                VALUES ('a','e','mentions','e','literature_claim','s','oa_paper','p1','text','human_approved','r');
        """)
    result = runner.invoke(app, args)
    assert result.exit_code == 1
    failures = {c["name"] for c in json.loads(result.output)["checks"] if not c["passed"]}
    assert failures == {
        "results_dir_compliance",
        "zero_paired_self_test",
        "zero_unapproved_source_in_approved_kg",
    }
