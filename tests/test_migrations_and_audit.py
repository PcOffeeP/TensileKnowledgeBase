import hashlib
import json
import sqlite3
from pathlib import Path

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


STAGE0_FIXTURE = Path(__file__).parent / "fixtures" / "stage0_schema.sql"


@pytest.mark.parametrize("populated", [False, True])
def test_legacy(tmp_path, populated):
    db = tmp_path / "old.db"
    with sqlite_session(db) as c:
        c.executescript(STAGE0_FIXTURE.read_text(encoding="utf-8"))
        c.execute(
            "INSERT INTO schema_migrations VALUES ('0001_initial_core', '2026-11-28T00:00:00Z')"
        )
        if populated:
            c.execute(
                "INSERT INTO datasets(dataset_id, name, data_modality, origin) "
                "VALUES ('d1', 'Real', 'video_only', 'real_experiment')"
            )
    if populated:
        with pytest.raises(RuntimeError, match="manual"):
            init_database(db)
        with sqlite_session(db, readonly=True) as c:
            assert c.execute("SELECT dataset_id FROM datasets").fetchone()[0] == "d1"
    else:
        tables = init_database(db)
        assert len(tables) == 13
        with sqlite_session(db, readonly=True) as c:
            cols = {r[1] for r in c.execute("PRAGMA table_info(schema_migrations)")}
            assert "ddl_sha256" in cols


def test_legacy_stage0_with_custom_index_refused(tmp_path):
    db = tmp_path / "stage0_custom_idx.db"
    with sqlite_session(db) as c:
        c.executescript(STAGE0_FIXTURE.read_text(encoding="utf-8"))
        c.execute(
            "INSERT INTO schema_migrations VALUES ('0001_initial_core', '2026-11-28T00:00:00Z')"
        )
        c.execute("CREATE UNIQUE INDEX idx_custom_dataset_name ON datasets(name)")
    with pytest.raises(RuntimeError, match="Unrecognized"):
        init_database(db)
    with sqlite_session(db, readonly=True) as c:
        idx = c.execute(
            "SELECT name FROM sqlite_schema WHERE type='index' AND name='idx_custom_dataset_name'"
        ).fetchone()
        assert idx is not None


@pytest.mark.parametrize(
    "setup_sql",
    [
        (
            "CREATE TABLE schema_migrations(version_id TEXT, applied_at TEXT, note TEXT);"
            "INSERT INTO schema_migrations VALUES ('0001_initial_core', 'now', 'other');"
        ),
        (
            "CREATE TABLE schema_migrations(version_id TEXT, applied_at TEXT);"
            "INSERT INTO schema_migrations VALUES ('9999_other_app', 'now');"
        ),
        (
            "CREATE TABLE schema_migrations(version_id TEXT, applied_at TEXT);"
            "CREATE TABLE custom_unknown_table(x INT);"
        ),
        (
            "CREATE TABLE schema_migrations(version_id TEXT, applied_at TEXT);"
            "CREATE VIEW custom_view AS SELECT 1 AS x;"
        ),
    ],
)
def test_legacy_unrecognized_db_refused_without_data_loss(tmp_path, setup_sql):
    db = tmp_path / "foreign.db"
    with sqlite_session(db) as c:
        c.executescript(setup_sql)
    with pytest.raises(RuntimeError, match="Unrecognized"):
        init_database(db)
    with sqlite_session(db, readonly=True) as c:
        objs = {r[0] for r in c.execute("SELECT name FROM sqlite_schema")}
        assert "schema_migrations" in objs


@pytest.mark.parametrize(
    "bad_sql",
    [
        "CREATE TABLE extra(x INT); ROLLBACK;",
        "CREATE TABLE extra(x INT); \ufeffCOMMIT;",
        "CREATE TABLE extra(x INT); SAVEPOINT sp1;",
        "PRAGMA foreign_keys = OFF; CREATE TABLE extra(x INT);",
    ],
)
def test_migration_rejects_transaction_control_statements(tmp_path, bad_sql):
    db = tmp_path / "tx_guard.db"
    init_database(db)
    (tmp_path / f"{SCHEMA_VERSION}.sql").write_text(load_schema_sql())
    (tmp_path / "0002_bad_tx.sql").write_text(bad_sql, encoding="utf-8")
    with pytest.raises(RuntimeError, match="transaction control"):
        init_database(db, migrations_dir=tmp_path)
    with sqlite_session(db, readonly=True) as c:
        assert not c.execute("SELECT 1 FROM sqlite_master WHERE name='extra'").fetchone()
        versions = [r[0] for r in c.execute("SELECT version_id FROM schema_migrations")]
        assert versions == [SCHEMA_VERSION]


def test_per_migration_backup_created_when_earlier_step_populates_db(tmp_path):
    db = tmp_path / "multi_step.db"
    init_database(db)
    (tmp_path / f"{SCHEMA_VERSION}.sql").write_text(load_schema_sql())
    (tmp_path / "0002_seed.sql").write_text(
        "INSERT INTO kg_entities(entity_id, category, canonical_name) "
        "VALUES ('seed_1', 'curve_feature', 'seed_feature');",
        encoding="utf-8",
    )
    (tmp_path / "0003_alter.sql").write_text(
        "CREATE TABLE migrated_extra(x INT);", encoding="utf-8"
    )
    assert "migrated_extra" in init_database(db, migrations_dir=tmp_path)
    backups = sorted(tmp_path.glob("multi_step.db.bak.*"))
    assert len(backups) == 1
    with sqlite_session(backups[0], readonly=True) as c:
        assert c.execute("SELECT entity_id FROM kg_entities").fetchone()[0] == "seed_1"
        assert not c.execute("SELECT 1 FROM sqlite_master WHERE name='migrated_extra'").fetchone()


def test_migration_allows_trigger_with_begin_end(tmp_path):
    db = tmp_path / "trigger_ok.db"
    init_database(db)
    (tmp_path / f"{SCHEMA_VERSION}.sql").write_text(load_schema_sql())
    (tmp_path / "0002_trigger.sql").write_text(
        "CREATE TABLE log_t(x INT);"
        "CREATE TRIGGER tr_log AFTER INSERT ON log_t BEGIN SELECT 1; END;",
        encoding="utf-8",
    )
    assert "log_t" in init_database(db, migrations_dir=tmp_path)


def test_readonly_snapshot_isolation_on_writable_live_db(tmp_path):
    db = tmp_path / "live.db"
    init_database(db)
    with sqlite_session(db) as w:
        w.execute(
            "INSERT INTO kg_entities(entity_id,category,canonical_name) VALUES ('e1','curve_feature','f1')"
        )
    with sqlite_session(db, readonly=True) as r:
        r.execute("BEGIN")
        assert r.execute("SELECT COUNT(*) FROM kg_entities").fetchone()[0] == 1
        with sqlite_session(db) as w2:
            w2.execute(
                "INSERT INTO kg_entities(entity_id,category,canonical_name) VALUES ('e2','curve_feature','f2')"
            )
            w2.commit()
            w2.execute("PRAGMA wal_checkpoint(PASSIVE)")
        # Active read transaction must still see its consistent snapshot (1 row, not torn state).
        assert r.execute("SELECT COUNT(*) FROM kg_entities").fetchone()[0] == 1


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


def test_audit_detects_forged_standard_chunk_and_windows_forward_slash_leak(tmp_path, monkeypatch):
    (tmp_path / "pyproject.toml").write_text('[project]\nname="tensile-kb"')
    monkeypatch.chdir(tmp_path)
    db = tmp_path / "var/audit_fk.db"
    init_database(db)
    # Bypass PRAGMA foreign_keys using a raw sqlite3 connection to simulate corrupted cross-table row.
    raw_conn = sqlite3.connect(str(db))
    try:
        raw_conn.execute(
            """INSERT INTO knowledge_sources
               (source_id, source_kind, title, standard_code, standard_version, fulltext_allowed)
               VALUES ('std_1', 'standard_summary', 'GB/T 228.1', 'GB/T 228.1', '2021', 0)"""
        )
        raw_conn.execute(
            """INSERT INTO retrieval_chunks
               (chunk_id, source_id, fulltext_allowed, chunk_index, origin_type, content, content_sha256, chunker_version)
               VALUES ('chk_forged', 'std_1', 1, 0, 'parsed_text', 'leaked', ?, '0.1.0')""",
            ("a" * 64,),
        )
        raw_conn.commit()
    finally:
        raw_conn.close()

    results = tmp_path / "docs/results"
    results.mkdir(parents=True)
    (results / "report.json").write_text(
        json.dumps({"source": "C:/Users/alice/docs/paper.pdf"}), encoding="utf-8"
    )
    runner = CliRunner()
    res = runner.invoke(app, ["audit", "--json", "--db", str(db)])
    assert res.exit_code == 1
    failures = {c["name"] for c in json.loads(res.output)["checks"] if not c["passed"]}
    assert {"zero_standard_fulltext", "foreign_key_integrity", "results_dir_compliance"} <= failures


def test_cli_init_db_rejects_var_symlink_escape_to_temp(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / "var").mkdir(parents=True)
    (root / "pyproject.toml").write_text('[project]\nname="tensile-kb"\n', encoding="utf-8")
    escape_target = tmp_path / "escaped.db"
    symlink_db = root / "var" / "escaped_link.db"
    symlink_db.symlink_to(escape_target)
    monkeypatch.chdir(root)

    runner = CliRunner()
    res = runner.invoke(app, ["init-db", "--db", str(symlink_db)])
    assert res.exit_code != 0
    assert isinstance(res.exception, PermissionError)
    assert not escape_target.exists()


def test_cli_init_db_preserves_posix_symlink_dotdot_semantics(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / "var" / "sets" / "trial").mkdir(parents=True)
    (root / "pyproject.toml").write_text('[project]\nname="tensile-kb"\n', encoding="utf-8")
    (root / "var" / "current").symlink_to(root / "var" / "sets" / "trial")

    outer_db = root / "var" / "kb.db"
    sets_db = root / "var" / "sets" / "kb.db"
    monkeypatch.chdir(root)

    runner = CliRunner()
    res = runner.invoke(app, ["init-db", "--db", "var/current/../kb.db"])
    assert res.exit_code == 0, res.output
    # POSIX target of var/current/../kb.db is var/sets/kb.db, NOT var/kb.db.
    assert sets_db.is_file()
    assert not outer_db.exists()
    audit_res = runner.invoke(app, ["audit", "--strict", "--db", "var/current/../kb.db"])
    assert audit_res.exit_code == 0, audit_res.output


def test_audit_markdown_cross_entry_ok_and_json_escaped_path_caught(tmp_path, monkeypatch):
    (tmp_path / "pyproject.toml").write_text('[project]\nname="tensile-kb"\n', encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    db = tmp_path / "var/kb.db"
    init_database(db)
    results = tmp_path / "docs/results"
    results.mkdir(parents=True)

    # Compliant Markdown containing both a standard_summary (false) and an oa_paper (true).
    (results / "sources.md").write_text(
        "# Sources\n\n"
        "```yaml\n"
        "source_id: std_1\n"
        "source_kind: standard_summary\n"
        "fulltext_allowed: false\n"
        "```\n\n"
        "```yaml\n"
        "source_id: oa_1\n"
        "source_kind: oa_paper\n"
        "fulltext_allowed: true\n"
        "license_note: CC-BY-4.0\n"
        "```\n",
        encoding="utf-8",
    )
    runner = CliRunner()
    ok = runner.invoke(app, ["audit", "--strict", "--db", str(db)])
    assert ok.exit_code == 0, ok.output

    # Non-compliant single Markdown block must still fail.
    (results / "bad.md").write_text(
        "```yaml\nsource_kind: standard_summary\nfulltext_allowed: true\n```\n",
        encoding="utf-8",
    )
    bad_md = runner.invoke(app, ["audit", "--json", "--db", str(db)])
    assert bad_md.exit_code == 1
    assert "bad.md" in bad_md.output
    (results / "bad.md").unlink()

    # JSON with escaped forward slashes (\/Users\/) must be caught via decoded value scan.
    (results / "escaped.json").write_text(
        '{"source": "\\/Users\\/alice\\/paper.pdf"}',
        encoding="utf-8",
    )
    bad_json = runner.invoke(app, ["audit", "--json", "--db", str(db)])
    assert bad_json.exit_code == 1
    assert "escaped.json" in bad_json.output
    (results / "escaped.json").unlink()

    # Markdown pipe table: compliant rows pass, violating standard_summary=true row fails.
    (results / "table_ok.md").write_text(
        "| source_id | source_kind | fulltext_allowed |\n"
        "| --- | --- | --- |\n"
        "| std_1 | standard_summary | false |\n"
        "| oa_1 | oa_paper | true |\n",
        encoding="utf-8",
    )
    assert runner.invoke(app, ["audit", "--strict", "--db", str(db)]).exit_code == 0

    (results / "table_bad.md").write_text(
        "| source_id | source_kind | fulltext_allowed |\n"
        "| --- | --- | --- |\n"
        "| std_1 | standard_summary | true |\n",
        encoding="utf-8",
    )
    bad_tbl = runner.invoke(app, ["audit", "--json", "--db", str(db)])
    assert bad_tbl.exit_code == 1
    assert "table_bad.md" in bad_tbl.output
    (results / "table_bad.md").unlink()

    # Cyclic YAML anchor in Markdown fenced block fails compliance safely without RecursionError.
    (results / "cyclic.md").write_text("```yaml\na: &a\n  - *a\n```\n", encoding="utf-8")
    bad_cyc = runner.invoke(app, ["audit", "--json", "--db", str(db)])
    assert bad_cyc.exit_code == 1
    assert "cyclic.md" in bad_cyc.output
