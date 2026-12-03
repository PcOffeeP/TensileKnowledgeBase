import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from test_curves_and_scalar import PEEK, SCALAR
from test_kg_and_neo4j import FakeDriver, dump
from test_visual_ingest_and_review import REAL, cli, csv_file, manifest, row
from typer.testing import CliRunner

from tensile_kb.audit import run_audit
from tensile_kb.cli import app
from tensile_kb.db.connection import sqlite_session
from tensile_kb.kg.neo4j_sync import sync_neo4j
from tensile_kb.kg.query import query_kg_and_rag
from tensile_kb.knowledge.chunking import ParsedPage, ParsedTable
from tensile_kb.knowledge.sources import ingest_papers
from tensile_kb.report import export_report_pack
from tensile_kb.retrieval.index import build_index

pytest_plugins = ["test_kg_and_neo4j"]


@pytest.fixture
def indexed(graph, tmp_path):
    db, doc, save = graph
    doc["entities"][0]["aliases"].append("PeekAlias")
    save()
    idx = tmp_path / "index"
    build_index(db, idx, dense_backend="local_hash")
    return db, idx


@pytest.mark.parametrize("mode", ["dense", "hybrid", "bm25"])
def test_joint(indexed, mode):
    db, idx = indexed

    def query(q, **kw):
        return query_kg_and_rag(db, q, index_dir=idx, mode=mode, **kw)

    r = query("请说明GB/T 228.1夹持根部断裂", kg_sources_only=True)
    assert r["backend"] == "sqlite" and r["kg_expanded"]
    assert r["clue_terms"] and r["retrieval_query"].endswith(" ".join(r["clue_terms"]))
    assert r["hits"] and all(h["kg_supported"] and not h["fulltext_allowed"] for h in r["hits"])
    assert any(h["matched_via_kg_chunk"] and h["supporting_assertion_ids"] for h in r["hits"])
    assert query("peekalias-cf20")["matched_entities"]
    assert not query("pe")["matched_entities"]
    assert any(
        e["category"] == "visual_phenomenon"
        for e in query("发生夹持处断裂时怎么办")["matched_entities"]
    )
    fallback = query("peekaliasxyz")
    assert not fallback["matched_entities"] and not fallback["kg_expanded"]
    if mode == "hybrid":
        assert fallback["hits"] and not any(h["kg_supported"] for h in fallback["hits"])
    assert not query("peekaliasxyz", kg_sources_only=True)["hits"]


class QueryDriver(FakeDriver):
    def run(self, statement, **params):
        if "RETURN s.snapshot_sha256 AS snapshot_sha256, s.epoch AS epoch" in statement:
            return SimpleNamespace(single=lambda: self.sync_states.get(params["state_uid"]))
        if not statement.startswith("MATCH (a:TKBAssertion:Assertion"):
            return super().run(statement, **params)
        ns = params["namespace"]
        active = "{tkb_namespace: $namespace, tkb_active: true}"
        managed = "{tkb_managed: true, tkb_namespace: $namespace}"

        def visible(key, label):
            n = self.nodes[key]
            return label in self.node_labels[key] and n["tkb_active"] and n["tkb_namespace"] == ns

        rows = []
        for key, a in self.nodes.items():
            if not visible(key, "Assertion"):
                continue
            item = {"assertion": a}
            for rel, col, label, var in [
                ("SUBJECT", "subject", "Entity", "sub"),
                ("OBJECT", "object", "Entity", "obj"),
                ("SUPPORTED_BY", "source", "Source", "s"),
                ("OBSERVED_IN", "record", "ExperimentRecord", "r"),
            ]:
                assert f"(a)-[:{rel} {managed}]->({var}:TKB{label}:{label} {active})" in statement
                targets = [
                    self.nodes[dst]
                    for uid, t, dst, owner in self.edges
                    if uid == key[1] and t == rel and owner == ns and visible(dst, label)
                ]
                item[col] = targets[0] if targets else None
            if item["subject"] and item["object"]:
                rows.append(item)
        return rows


def test_neo4j(indexed):
    db, idx = indexed
    driver = QueryDriver()

    def query(driver):
        return query_kg_and_rag(db, "GB/T 228.1", index_dir=idx, driver=driver, backend="neo4j")

    with pytest.raises(RuntimeError, match="sync-neo4j"):
        query(driver)
    sync_neo4j(db, driver=driver)
    result = query(driver)
    expected = query_kg_and_rag(db, "GB/T 228.1", index_dir=idx)
    assert result == dict(expected, backend="neo4j", namespace="tensile_kb")
    lost = driver.edges.pop()
    with pytest.raises(RuntimeError):
        query(driver)
    driver.edges.add(lost)
    with sqlite_session(db) as c:
        c.execute("UPDATE kg_assertions SET review_status='rejected'")
    with pytest.raises(RuntimeError, match="sync-neo4j"):
        query(driver)

    def unavailable(**kw):
        raise OSError("offline")

    driver.session = unavailable
    with pytest.raises(RuntimeError, match="offline"):
        query(driver)
    result = query_kg_and_rag(db, "GB/T 228.1", index_dir=idx)
    assert not result["assertions"] and not result["clue_terms"]


def test_gates(indexed, monkeypatch):
    db, idx = indexed
    build_index(db, idx, include_draft=True, dense_backend="local_hash")
    with pytest.raises(ValueError, match="formal"):
        query_kg_and_rag(db, "test", index_dir=idx)
    assert query_kg_and_rag(db, "test", index_dir=idx, allow_draft_index=True)["warning"]
    monkeypatch.setitem(sys.modules, "neo4j", None)
    with pytest.raises(ImportError):
        query_kg_and_rag(db, "test", backend="neo4j", index_dir=idx)


@pytest.mark.parametrize(
    "options",
    [
        {"mode": "all"},
        {"top_k": 0},
        {"candidate_top_k": 0},
        {"kg_limit": 0},
        {"direction": "sideways"},
        {"category": "bogus"},
        {"assertion_kind": "unknown"},
        {"backend": "neo4j", "namespace": ":"},
        {"backend": "neo4j", "database": " "},
    ],
)
def test_options(indexed, options):
    db, idx = indexed
    with pytest.raises(ValueError):
        query_kg_and_rag(db, "test", index_dir=idx, **options)


def test_export_collision_and_rollback(indexed, tmp_path, monkeypatch):
    db, idx = indexed
    out = tmp_path / "pack"
    out.mkdir()
    second = out / "summary.md"
    second.write_text("existing")
    with pytest.raises(FileExistsError):
        export_report_pack(db, out, index_dir=idx)
    assert second.read_text() == "existing" and not (out / "summary.json").exists()
    second.unlink()
    link = os.link

    def race(src, dst):
        if dst == second:
            second.write_text("competing writer")
        return link(src, dst)

    monkeypatch.setattr(os, "link", race)
    with pytest.raises(FileExistsError):
        export_report_pack(db, out, index_dir=idx)
    assert second.read_text() == "competing writer" and list(out.iterdir()) == [second]


def test_export_overwrite_midway_failure_restores_prior_files(indexed, tmp_path, monkeypatch):
    db, idx = indexed
    out = tmp_path / "pack_overwrite"
    export_report_pack(db, out, index_dir=idx)
    first = out / "summary.json"
    second = out / "summary.md"
    old_json = first.read_bytes()
    old_md = second.read_bytes()

    with sqlite_session(db) as c:
        c.execute("UPDATE kg_assertions SET review_status='rejected'")

    real_replace = os.replace

    def fail_on_second(src, dst):
        if Path(dst) == second:
            raise OSError("simulated disk error on summary.md")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_on_second)
    with pytest.raises(OSError, match="simulated disk error"):
        export_report_pack(db, out, index_dir=idx, overwrite=True)

    assert first.read_bytes() == old_json
    assert second.read_bytes() == old_md
    assert sorted(p.name for p in out.iterdir()) == ["summary.json", "summary.md"]


def test_export_overwrite_restore_failure_preserves_backup(indexed, tmp_path, monkeypatch):
    db, idx = indexed
    out = tmp_path / "pack_restore_fail"
    export_report_pack(db, out, index_dir=idx)
    first = out / "summary.json"
    second = out / "summary.md"
    old_json = first.read_bytes()
    old_md = second.read_bytes()

    with sqlite_session(db) as c:
        c.execute("UPDATE kg_assertions SET review_status='rejected'")

    real_replace = os.replace
    calls = 0

    def fail_after_first(src, dst):
        nonlocal calls
        calls += 1
        if calls == 1:
            return real_replace(src, dst)
        raise OSError("persistent rename error")

    monkeypatch.setattr(os, "replace", fail_after_first)
    with pytest.raises(RuntimeError, match="backup preserved at"):
        export_report_pack(db, out, index_dir=idx, overwrite=True)

    assert second.read_bytes() == old_md
    extra_files = [p for p in out.iterdir() if p.name not in {"summary.json", "summary.md"}]
    assert len(extra_files) == 1
    assert extra_files[0].read_bytes() == old_json


def test_export_overwrite_restore_and_cleanup_failure_reports_backup_via_cli(
    indexed, tmp_path, monkeypatch
):
    db, idx = indexed
    out = tmp_path / "pack_perm_revoked"
    export_report_pack(db, out, index_dir=idx)
    first = out / "summary.json"
    second = out / "summary.md"
    old_json = first.read_bytes()
    old_md = second.read_bytes()

    with sqlite_session(db) as c:
        c.execute("UPDATE kg_assertions SET review_status='rejected'")

    real_replace = os.replace
    real_unlink = Path.unlink
    revoked = False

    def replace_then_revoke(src, dst):
        nonlocal revoked
        if not revoked:
            revoked = True
            return real_replace(src, dst)
        raise PermissionError("directory write permission revoked")

    def fail_unlink_when_revoked(self, missing_ok=False):
        if revoked and self.parent == out:
            raise PermissionError("cannot unlink after permission revoked")
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(os, "replace", replace_then_revoke)
    monkeypatch.setattr(Path, "unlink", fail_unlink_when_revoked)

    result = CliRunner().invoke(
        app,
        ["report", "export", "--db", str(db), "--index-dir", str(idx), "--output-dir", str(out), "--overwrite"],
    )
    assert result.exit_code == 1
    assert "backup preserved at " in result.output
    assert "cleanup errors:" in result.output

    preserved_name = result.output.split("backup preserved at ", 1)[1].split(" ", 1)[0]
    backup_path = out / preserved_name
    assert backup_path.is_file()
    assert backup_path.read_bytes() == old_json
    assert second.read_bytes() == old_md


def test_export_rejects_embedded_private_path_in_license_note(graph, tmp_path):
    db, _, save = graph
    save()
    scalar = tmp_path / "scalar.csv"
    scalar.write_text("temperature,strength\n350,95\n")
    for idx_i, note in enumerate(
        (
            "CC-BY-4.0；许可文件在 /mnt/lab-private/LICENSE.pdf",
            "https://doi.org/10.5281/zenodo.16815549，许可文件在/mnt/lab-private/LICENSE.pdf",
            "许可证：https://example.org/license（本地副本：/mnt/lab-private/LICENSE.pdf）",
            "许可证：https://example.org/license（本地副本：/backup/实验室/LICENSE.pdf）",
            "许可证：https://example.org/license（本地副本=/backup/实验室/LICENSE.pdf）",
            "许可文件（/backup/实验室/LICENSE.pdf）",
            "许可文件（/备份：实验室/LICENSE.pdf）",
            "许可文件（/备份=实验室/LICENSE.pdf）",
            "许可文件在 /data/实验室/LICENSE.pdf",
            "许可文件在/data/实验室/LICENSE.pdf",
            "许可文件位于/data/实验室/LICENSE.pdf",
            "许可证见/data/实验室/LICENSE.pdf",
        )
    ):
        bad_cfg = dump(
            tmp_path / f"embedded_path_scalar_{idx_i}.yaml",
            dict(
                yaml.safe_load(SCALAR.read_text()),
                dataset_id=f"embedded_path_ds_{idx_i}",
                source_uri="https://doi.org/10.5281/zenodo.16815549",
                license_note=note,
            ),
        )
        bad_ingest = CliRunner().invoke(
            app, ["ingest", "scalar", "--config", str(bad_cfg), "--file", str(scalar), "--db", str(db)]
        )
        assert bad_ingest.exit_code == 1
        assert "non-portable" in bad_ingest.output

    # Valid public URL (including CJK parentheses) and relative paths (including /data/, CJK parens,
    # and words ending in 见 like 审阅意见/...) must pass ingest, export, and audit.
    good_note = (
        "CC-BY-4.0；相对路径 实验数据（公开）/曲线/说明.pdf、实验数据/data/说明.pdf、"
        "审阅意见/实验数据/说明.pdf、团队可见/实验数据/说明.pdf 与 实验数据/实验室/曲线清单.csv，"
        "公开链接 https://example.org/实验数据（公开）/曲线/说明.pdf"
    )
    good_cfg = dump(
        tmp_path / "valid_cjk_rel_scalar.yaml",
        dict(
            yaml.safe_load(SCALAR.read_text()),
            dataset_id="valid_cjk_rel_ds",
            source_uri="https://doi.org/10.5281/zenodo.16815549",
            license_note=good_note,
        ),
    )
    cli("ingest", "scalar", "--config", good_cfg, "--file", scalar, "--db", db)
    clean_out = tmp_path / "clean_cjk_rel"
    export_report_pack(db, clean_out)
    assert run_audit(db, results_dir=clean_out).passed
    exported_json = (clean_out / "summary.json").read_text()
    assert "实验数据（公开）/曲线/说明.pdf" in exported_json
    assert "实验数据/data/说明.pdf" in exported_json
    assert "审阅意见/实验数据/说明.pdf" in exported_json
    assert "团队可见/实验数据/说明.pdf" in exported_json
    assert "https://example.org/实验数据（公开）/曲线/说明.pdf" in exported_json

    # Pre-existing DB rows with embedded absolute paths must be rejected by both export and audit
    # without publishing any report files.
    for case_id, bad_text in (
        ("legacy_no_space", "https://doi.org/10.5281/zenodo.16815549，许可文件在/mnt/lab-private/LICENSE.pdf"),
        ("legacy_url_comment", "许可证：https://example.org/license（本地副本：/backup/实验室/LICENSE.pdf）"),
        ("legacy_url_eq", "许可证：https://example.org/license（本地副本=/backup/实验室/LICENSE.pdf）"),
        ("legacy_paren_custom", "许可文件（/backup/实验室/LICENSE.pdf）"),
        ("legacy_seg_colon", "许可文件（/备份：实验室/LICENSE.pdf）"),
        ("legacy_seg_eq", "许可文件（/备份=实验室/LICENSE.pdf）"),
        ("legacy_no_space_data", "许可文件在/data/实验室/LICENSE.pdf"),
        ("legacy_located_data", "许可文件位于/data/实验室/LICENSE.pdf"),
        ("legacy_license_see", "许可证见/data/实验室/LICENSE.pdf"),
        ("legacy_unicode", "许可文件在 /data/实验室/LICENSE.pdf"),
    ):
        case_db = tmp_path / f"{case_id}.db"
        case_db.write_bytes(db.read_bytes())
        with sqlite_session(case_db) as c:
            c.execute(
                "INSERT INTO datasets(dataset_id,name,data_modality,origin,source_uri,license_note) "
                "VALUES(?,?,'scalar_table','public_dataset','https://doi.org/10.5281/zenodo.16815549',?)",
                (case_id, case_id, bad_text),
            )
        out = tmp_path / f"blocked_{case_id}"
        with pytest.raises(ValueError, match="private paths"):
            export_report_pack(case_db, out)
        assert list(out.iterdir()) == []

        polluted = tmp_path / f"polluted_{case_id}"
        polluted.mkdir()
        (polluted / "summary.md").write_text(bad_text + "\n")
        assert not run_audit(case_db, results_dir=polluted).passed


def test_export_refuses_to_run_without_cross_process_lock(indexed, tmp_path, monkeypatch):
    import tensile_kb.report as report_mod

    db, idx = indexed
    restricted_parent = tmp_path / "restricted_parent"
    restricted_parent.mkdir()
    out = restricted_parent / "shared_dir"
    out.mkdir()
    # Lock anchor is the resolved output dir itself: identical across UIDs and requires no parent read.
    monkeypatch.setattr(os, "getuid", lambda: 1001)
    anchor_a = report_mod._lock_target_for_output(out)
    monkeypatch.setattr(os, "getuid", lambda: 1002)
    anchor_b = report_mod._lock_target_for_output(out)
    assert anchor_a == anchor_b == out.resolve()

    if hasattr(os, "chmod") and (not hasattr(os, "geteuid") or os.geteuid() != 0):
        restricted_parent.chmod(0o111)
        try:
            export_report_pack(db, out, index_dir=idx)
            export_report_pack(db, out, index_dir=idx, overwrite=True)
        finally:
            restricted_parent.chmod(0o755)
        assert (out / "summary.json").is_file() and (out / "summary.md").is_file()

        write_only_out = tmp_path / "write_only_dir"
        write_only_out.mkdir()
        write_only_out.chmod(0o300)
        try:
            with pytest.raises(PermissionError, match="readable for cross-process locking"):
                export_report_pack(db, write_only_out, index_dir=idx)
        finally:
            write_only_out.chmod(0o755)

    monkeypatch.setattr(report_mod, "fcntl", None)
    with pytest.raises(RuntimeError, match="cross-process file locking"):
        export_report_pack(db, tmp_path / "no_flock", index_dir=idx)


def test_export_cross_process_different_tmpdir_serializes_overwrite(indexed, tmp_path):
    db_a, idx_a = indexed
    db_b = tmp_path / "kg_b.db"
    db_b.write_bytes(db_a.read_bytes())
    with sqlite_session(db_b) as c:
        c.execute("UPDATE kg_assertions SET review_status='rejected'")

    out = tmp_path / "cross_proc_pack"
    export_report_pack(db_a, out, index_dir=idx_a)

    tmp_a = tmp_path / "tmpdir_a"
    tmp_b = tmp_path / "tmpdir_b"
    tmp_a.mkdir()
    tmp_b.mkdir()
    a_first_done = tmp_path / "a_first_done.flag"
    release_a = tmp_path / "release_a.flag"
    b_saw_contention = tmp_path / "b_saw_contention.flag"
    b_entered_publish = tmp_path / "b_entered_publish.flag"

    script_a = f"""
import os, time
from pathlib import Path
from tensile_kb.report import export_report_pack

out = Path({str(out)!r})
a_first_done = Path({str(a_first_done)!r})
release_a = Path({str(release_a)!r})
real_replace = os.replace
seen = False

def gated_replace(src, dst):
    global seen
    res = real_replace(src, dst)
    if Path(dst) == out / "summary.json" and not seen:
        seen = True
        a_first_done.write_text("1")
        deadline = time.monotonic() + 5.0
        while not release_a.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
    return res

os.replace = gated_replace
export_report_pack(Path({str(db_a)!r}), out, overwrite=True)
"""
    script_b = f"""
import fcntl, os
from pathlib import Path
from tensile_kb.config import find_project_root
from tensile_kb.report import _lock_target_for_output, export_report_pack

out = Path({str(out)!r})
saw = Path({str(b_saw_contention)!r})
entered = Path({str(b_entered_publish)!r})
anchor = _lock_target_for_output(out, find_project_root())
fd = os.open(anchor, os.O_RDONLY)
try:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        saw.write_text("blocked")
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        saw.write_text("uncontested")
finally:
    os.close(fd)

real_replace = os.replace

def mark_replace(src, dst):
    entered.write_text("1")
    return real_replace(src, dst)

os.replace = mark_replace
export_report_pack(Path({str(db_b)!r}), out, overwrite=True)
"""
    env_a = {**os.environ, "TMPDIR": str(tmp_a)}
    env_b = {**os.environ, "TMPDIR": str(tmp_b)}
    proc_a = subprocess.Popen([sys.executable, "-c", script_a], env=env_a)
    proc_b = None
    try:
        deadline = time.monotonic() + 5.0
        while not a_first_done.exists() and time.monotonic() < deadline:
            assert proc_a.poll() is None, f"process A exited early: {proc_a.returncode}"
            time.sleep(0.01)
        assert a_first_done.exists()

        proc_b = subprocess.Popen([sys.executable, "-c", script_b], env=env_b)
        deadline = time.monotonic() + 5.0
        while not b_saw_contention.exists() and time.monotonic() < deadline:
            assert proc_b.poll() is None, f"process B exited early: {proc_b.returncode}"
            time.sleep(0.01)
        assert b_saw_contention.read_text() == "blocked"
        assert proc_b.poll() is None
        assert not b_entered_publish.exists()

        release_a.write_text("1")
        assert proc_a.wait(timeout=10.0) == 0
        assert proc_b.wait(timeout=10.0) == 0
    finally:
        release_a.write_text("1")
        if proc_a.poll() is None:
            proc_a.kill()
        if proc_b is not None and proc_b.poll() is None:
            proc_b.kill()

    assert b_entered_publish.exists()
    assert sorted(p.name for p in out.iterdir()) == ["summary.json", "summary.md"]
    payload = json.loads((out / "summary.json").read_text())
    md = (out / "summary.md").read_text()
    assert payload["kg_summary"]["approved_snapshot_counts"]["assertions"] == 0
    assert "assertions=0" in md


def test_export_first_failure_rollback_does_not_break_waiting_process(indexed, tmp_path):
    """When A creates output_dir, writes summary.json, then fails on summary.md and removes the
    new empty directory inside the shared parent lock, waiting B still publishes a clean pack."""
    db_good, idx = indexed
    out = tmp_path / "brand_new_pack"
    tmp_a = tmp_path / "first_tmp_a"
    tmp_b = tmp_path / "first_tmp_b"
    tmp_a.mkdir()
    tmp_b.mkdir()
    a_first_linked = tmp_path / "a_first_linked.flag"
    release_a = tmp_path / "release_first_a.flag"
    b_blocked = tmp_path / "b_blocked.flag"

    script_a = f"""
import os, time
from pathlib import Path
import tensile_kb.report as report_mod

out = Path({str(out)!r})
a_first_linked = Path({str(a_first_linked)!r})
release_a = Path({str(release_a)!r})
real_link = os.link
seen = False

def fail_second_link(src, dst):
    global seen
    if Path(dst) == out / "summary.json" and not seen:
        seen = True
        res = real_link(src, dst)
        a_first_linked.write_text("1")
        deadline = time.monotonic() + 5.0
        while not release_a.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        return res
    raise OSError("simulated publish failure on summary.md")

os.link = fail_second_link
try:
    report_mod.export_report_pack(Path({str(db_good)!r}), out, index_dir=Path({str(idx)!r}))
except OSError:
    raise SystemExit(7)
raise SystemExit(1)
"""
    script_b = f"""
import fcntl, os
from pathlib import Path
from tensile_kb.config import find_project_root
from tensile_kb.report import _lock_target_for_output, export_report_pack

out = Path({str(out)!r})
b_blocked = Path({str(b_blocked)!r})
anchor = _lock_target_for_output(out, find_project_root())
fd = os.open(anchor, os.O_RDONLY)
try:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        b_blocked.write_text("blocked")
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        b_blocked.write_text("uncontested")
finally:
    os.close(fd)

export_report_pack(Path({str(db_good)!r}), out, index_dir=Path({str(idx)!r}))
"""
    proc_a = subprocess.Popen([sys.executable, "-c", script_a], env={**os.environ, "TMPDIR": str(tmp_a)})
    proc_b = None
    try:
        deadline = time.monotonic() + 5.0
        while not a_first_linked.exists() and time.monotonic() < deadline:
            assert proc_a.poll() is None, f"process A exited early: {proc_a.returncode}"
            time.sleep(0.01)
        assert a_first_linked.exists()
        assert (out / "summary.json").exists()

        proc_b = subprocess.Popen([sys.executable, "-c", script_b], env={**os.environ, "TMPDIR": str(tmp_b)})
        deadline = time.monotonic() + 5.0
        while not b_blocked.exists() and time.monotonic() < deadline:
            assert proc_b.poll() is None, f"process B exited early: {proc_b.returncode}"
            time.sleep(0.01)
        assert b_blocked.read_text() == "blocked"
        assert proc_b.poll() is None

        release_a.write_text("1")
        assert proc_a.wait(timeout=10.0) == 7
        assert proc_b.wait(timeout=10.0) == 0
    finally:
        release_a.write_text("1")
        if proc_a.poll() is None:
            proc_a.kill()
        if proc_b is not None and proc_b.poll() is None:
            proc_b.kill()

    assert sorted(p.name for p in out.iterdir()) == ["summary.json", "summary.md"]
    payload = json.loads((out / "summary.json").read_text())
    assert payload["kg_summary"]["approved_snapshot_counts"]["assertions"] == 36
    assert "assertions=36" in (out / "summary.md").read_text()


def test_export_overwrite_serializes_read_and_publish_across_revocation(
    indexed, tmp_path, monkeypatch
):
    """A's snapshot read and publish are serialized under the stable lock so stale pre-revocation
    reads can never overwrite B's post-revocation report."""
    import tensile_kb.report as report_mod

    db, idx = indexed
    out = tmp_path / "revocation_pack"
    export_report_pack(db, out, index_dir=idx)

    a_read_done = threading.Event()
    release_a = threading.Event()
    b_at_lock = threading.Event()
    real_collect = report_mod._collect
    real_lock = report_mod._output_dir_lock
    call_count = 0
    lock_attempts = 0
    guard = threading.Lock()

    def gated_lock(*args, **kwargs):
        nonlocal lock_attempts
        with guard:
            lock_attempts += 1
            attempt = lock_attempts
        if attempt == 2:
            b_at_lock.set()
        return real_lock(*args, **kwargs)

    def gated_collect(*args, **kwargs):
        nonlocal call_count
        result = real_collect(*args, **kwargs)
        with guard:
            call_count += 1
            is_first = call_count == 1
        if is_first:
            a_read_done.set()
            release_a.wait(timeout=5.0)
        return result

    monkeypatch.setattr(report_mod, "_output_dir_lock", gated_lock)
    monkeypatch.setattr(report_mod, "_collect", gated_collect)

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_a = pool.submit(export_report_pack, db, out, index_dir=idx, overwrite=True)
        assert a_read_done.wait(timeout=5.0)
        # Revoke all assertions in the same SQLite DB after A read, then start B.
        with sqlite_session(db) as c:
            c.execute("UPDATE kg_assertions SET review_status='rejected'")
        fut_b = pool.submit(export_report_pack, db, out, index_dir=idx, overwrite=True)
        assert b_at_lock.wait(timeout=5.0)
        # B is waiting at the lock and cannot collect or publish until A releases it.
        with guard:
            assert call_count == 1
        release_a.set()
        fut_a.result(timeout=5.0)
        fut_b.result(timeout=5.0)

    payload = json.loads((out / "summary.json").read_text())
    md = (out / "summary.md").read_text()
    assert payload["kg_summary"]["approved_snapshot_counts"]["assertions"] == 0
    assert payload["kg_summary"]["approved_cases"] == []
    assert "assertions=0" in md


def test_export_concurrent_overwrite_keeps_json_and_markdown_from_same_snapshot(
    indexed, tmp_path, monkeypatch
):
    db_a, idx_a = indexed
    db_b = tmp_path / "kg_b.db"
    db_b.write_bytes(db_a.read_bytes())
    with sqlite_session(db_b) as c:
        c.execute("UPDATE kg_assertions SET review_status='rejected'")

    out = tmp_path / "concurrent_pack"
    export_report_pack(db_a, out, index_dir=idx_a)

    real_replace = os.replace
    a_replaced_first = threading.Event()
    allow_a_second = threading.Event()
    first_seen = False
    state_lock = threading.Lock()

    def staggered_replace(src, dst):
        nonlocal first_seen
        result = real_replace(src, dst)
        if Path(dst) == out / "summary.json":
            with state_lock:
                is_first = not first_seen
                first_seen = True
            if is_first:
                a_replaced_first.set()
                allow_a_second.wait(timeout=0.3)
        return result

    monkeypatch.setattr(os, "replace", staggered_replace)
    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_a = pool.submit(export_report_pack, db_a, out, overwrite=True)
        assert a_replaced_first.wait(timeout=2.0)
        fut_b = pool.submit(export_report_pack, db_b, out, overwrite=True)
        # Give B a chance to contend on the directory lock while A is paused between the two replaces.
        threading.Event().wait(0.05)
        allow_a_second.set()
        fut_a.result(timeout=5.0)
        fut_b.result(timeout=5.0)

    payload = json.loads((out / "summary.json").read_text())
    md = (out / "summary.md").read_text()
    approved = payload["kg_summary"]["approved_snapshot_counts"]["assertions"]
    assert approved in {0, 36}
    assert f"assertions={approved}" in md


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX mkfifo required")
def test_export_overwrite_rejects_fifo_without_blocking(indexed, tmp_path):
    db, idx = indexed
    out = tmp_path / "pack_fifo"
    out.mkdir()
    fifo = out / "summary.json"
    second = out / "summary.md"
    os.mkfifo(fifo)
    second.write_text("prior markdown")

    with pytest.raises(PermissionError, match="regular file"):
        export_report_pack(db, out, index_dir=idx, overwrite=True)

    assert second.read_text() == "prior markdown"
    assert sorted(p.name for p in out.iterdir()) == ["summary.json", "summary.md"]


def test_export_stage_write_failure_cleans_temp_files(indexed, tmp_path, monkeypatch):
    import tensile_kb.report as report_mod

    db, idx = indexed
    out = tmp_path / "pack_disk_full"
    out.mkdir()
    real_ntf = report_mod.NamedTemporaryFile

    class _FailingStream:
        def __init__(self, inner):
            self._inner = inner
            self.name = inner.name

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            self._inner.close()
            return False

        def write(self, data):
            raise OSError("No space left on device")

    monkeypatch.setattr(
        report_mod, "NamedTemporaryFile", lambda *a, **kw: _FailingStream(real_ntf(*a, **kw))
    )
    with pytest.raises(OSError, match="No space left on device"):
        export_report_pack(db, out, index_dir=idx)
    assert list(out.iterdir()) == []
    new_out = tmp_path / "pack_disk_full_new"
    with pytest.raises(OSError, match="No space left on device"):
        export_report_pack(db, new_out, index_dir=idx)
    assert list(new_out.iterdir()) == []


def test_export_sanitizes_signed_source_uri_and_free_text_locator(graph, tmp_path, monkeypatch):
    db, doc, save = graph
    secret_sig = "SECRET_TOKEN_XYZ_98765"
    encoded_sig = "ENCODED_SECRET_777"
    pasted_fulltext = "PASTE_STANDARD_FULLTEXT_PARAGRAPH_DO_NOT_LEAK"
    prefixed_free_text = "Section Confidential-Formula"
    doc["assertions"][0]["evidence_locator"] = pasted_fulltext
    doc["assertions"][1]["evidence_locator"] = prefixed_free_text

    papers = tmp_path / "papers_loc"
    papers.mkdir()
    pdf = papers / "loc.pdf"
    pdf.write_bytes(b"locator fixture")
    monkeypatch.setattr(
        "tensile_kb.knowledge.chunking.extract_pdf_pages_pymupdf",
        lambda data: [
            ParsedPage(2, [ParsedTable("Table 1", [["Material", "UTS (MPa)"], ["PEEK", "95"]])])
        ],
    )
    entry = {
        "source_id": "paper_loc",
        "title": "OA locator fixture",
        "doi": "10.1234/peek-loc",
        "year": 2024,
        "review_status": "human_approved",
        "reviewed_at": "2025-01-01",
        "reviewer": "fixture",
        "license_note": "CC BY",
        "fulltext_allowed": True,
        "local_rel_path": pdf.name,
    }
    ingest_papers(db, dump(tmp_path / "oa_loc.yaml", {"papers": [entry]}), papers_dir=papers)
    with sqlite_session(db, readonly=True) as c:
        table_cid = c.execute(
            "SELECT chunk_id FROM retrieval_chunks WHERE source_id='paper_loc' AND origin_type='parsed_table'"
        ).fetchone()[0]

    oa_bad_loc = dict(
        doc["assertions"][2],
        assertion_id="oa_bad_locator",
        assertion_kind="literature_claim",
        source_id="paper_loc",
        source_kind="oa_paper",
        evidence_quote="PEEK | 95",
        evidence_locator=prefixed_free_text,
        qualifiers={"chunk_id": table_cid},
    )
    oa_good_loc = dict(
        doc["assertions"][3],
        assertion_id="oa_good_locator",
        assertion_kind="literature_claim",
        source_id="paper_loc",
        source_kind="oa_paper",
        evidence_quote="PEEK | 95",
        evidence_locator="Table 1",
        qualifiers={"chunk_id": table_cid},
    )
    doc["assertions"].extend([oa_bad_loc, oa_good_loc])
    save()

    signed_cfg = dump(
        tmp_path / "signed_scalar.yaml",
        dict(
            yaml.safe_load(SCALAR.read_text()),
            dataset_id="signed_scalar_ds",
            source_uri=f"https://downloads.example.com/archive.csv?sig={secret_sig}&expires=9999",
        ),
    )
    encoded_doi_cfg = dump(
        tmp_path / "encoded_doi_scalar.yaml",
        dict(
            yaml.safe_load(SCALAR.read_text()),
            dataset_id="encoded_doi_ds",
            source_uri=f"https://doi.org/10.5281/zenodo.16815549%3Ftoken%3D{encoded_sig}",
        ),
    )
    doi_cfg = dump(
        tmp_path / "doi_scalar.yaml",
        dict(
            yaml.safe_load(SCALAR.read_text()),
            dataset_id="doi_scalar_ds",
            source_uri="https://doi.org/10.5281/zenodo.16815549",
        ),
    )
    scalar = tmp_path / "scalar.csv"
    scalar.write_text("temperature,strength\n350,95\n")
    cli("ingest", "scalar", "--config", signed_cfg, "--file", scalar, "--db", db)
    cli("ingest", "scalar", "--config", encoded_doi_cfg, "--file", scalar, "--db", db)
    cli("ingest", "scalar", "--config", doi_cfg, "--file", scalar, "--db", db)

    out = tmp_path / "sanitized_pack"
    export_report_pack(db, out)
    json_text = (out / "summary.json").read_text()
    md_text = (out / "summary.md").read_text()
    for forbidden in (secret_sig, encoded_sig, "downloads.example.com", pasted_fulltext, "Confidential-Formula"):
        assert forbidden not in json_text and forbidden not in md_text

    payload = json.loads(json_text)
    ds_uris = {d["dataset_id"]: d["source_uri"] for d in payload["datasets"]}
    assert ds_uris["signed_scalar_ds"] is None
    assert ds_uris["encoded_doi_ds"] is None
    assert ds_uris["doi_scalar_ds"] == "https://doi.org/10.5281/zenodo.16815549"

    locators = {c["assertion_id"]: c["evidence_locator"] for c in payload["kg_summary"]["approved_cases"]}
    # Both standard fixtures match scope_summary chunks; verify exact bound section resolution.
    assert locators[doc["assertions"][0]["assertion_id"]] == "scope_summary"
    assert locators[doc["assertions"][1]["assertion_id"]] == "scope_summary"
    assert locators["oa_bad_locator"] is None
    assert locators["oa_good_locator"] == "Table 1"
    assert run_audit(db, results_dir=out).passed


def test_chroma_source_filter_and_multichunk_table_distinction(graph, tmp_path, monkeypatch):
    db, doc, save = graph
    claim = doc["assertions"][0]
    papers = tmp_path / "papers"
    papers.mkdir()
    pdf = papers / "multi.pdf"
    pdf.write_bytes(b"multi-chunk fixture")

    def layout(data):
        return [
            ParsedPage(
                1,
                ["Introduction: PEEK tensile properties overview and discussion."],
            ),
            ParsedPage(
                2,
                [
                    "Results: PEEK tensile properties measured in Table 1.",
                    ParsedTable("Table 1", [["Material", "UTS (MPa)"], ["PEEK", "95"]]),
                ],
            ),
        ]

    monkeypatch.setattr("tensile_kb.knowledge.chunking.extract_pdf_pages_pymupdf", layout)
    entry = {
        "source_id": "paper_multi",
        "title": "OA multi-chunk fixture",
        "doi": "10.1234/peek-multi",
        "year": 2024,
        "review_status": "human_approved",
        "reviewed_at": "2025-01-01",
        "reviewer": "fixture",
        "license_note": "CC BY",
        "fulltext_allowed": True,
        "local_rel_path": pdf.name,
    }
    ingest_papers(db, dump(tmp_path / "oa_multi.yaml", {"papers": [entry]}), papers_dir=papers)
    with sqlite_session(db, readonly=True) as c:
        table_chunk_id = c.execute(
            "SELECT chunk_id FROM retrieval_chunks WHERE source_id='paper_multi' AND origin_type='parsed_table'"
        ).fetchone()[0]
        total_chunks = c.execute(
            "SELECT count(*) FROM retrieval_chunks WHERE source_id='paper_multi'"
        ).fetchone()[0]
    assert total_chunks >= 2

    claim.update(
        assertion_kind="literature_claim",
        source_id="paper_multi",
        source_kind="oa_paper",
        evidence_quote="PEEK | 95",
        evidence_locator="Table 1",
        qualifiers={"chunk_id": table_chunk_id},
    )
    doc["assertions"] = [claim]
    save()

    class _FakeChroma:
        def __init__(self):
            self.items = {}
            self.last_where = None

        def add(self, *, ids, embeddings, metadatas):
            for cid, emb, meta in zip(ids, embeddings, metadatas, strict=True):
                self.items[cid] = (emb, meta)

        def get(self, include=()):
            return {"ids": list(self.items)}

        def _matches(self, meta, where):
            if where is None:
                return True
            if "$and" in where:
                return all(self._matches(meta, clause) for clause in where["$and"])
            for k, v in where.items():
                if isinstance(v, dict) and "$in" in v:
                    if meta.get(k) not in v["$in"]:
                        return False
                elif meta.get(k) != v:
                    return False
            return True

        def query(self, *, query_embeddings, where=None, n_results=5, include=("distances",)):
            self.last_where = where
            matched = [cid for cid, (_, meta) in self.items.items() if self._matches(meta, where)]
            return {"ids": [matched[:n_results]], "distances": [[0.1 for _ in matched[:n_results]]]}

    fake_chroma = _FakeChroma()
    monkeypatch.setattr("tensile_kb.retrieval.dense.collection", lambda directory, create=False: fake_chroma)
    def embed(texts):
        return [[1.0, 0.0] for _ in texts]

    idx = tmp_path / "chroma_idx"
    build_index(db, idx, dense_backend="chroma_bge_m3", embedder=embed)
    res = query_kg_and_rag(
        db,
        claim["subject_id"],
        index_dir=idx,
        mode="hybrid",
        top_k=10,
        kg_sources_only=True,
        embedder=embed,
    )
    assert fake_chroma.last_where == {"source_id": {"$in": ["paper_multi"]}}
    assert len(res["hits"]) >= 2
    assert all(h["source_id"] == "paper_multi" and h["kg_supported"] for h in res["hits"])
    chunk_flags = {h["chunk_id"]: h["matched_via_kg_chunk"] for h in res["hits"]}
    assert chunk_flags[table_chunk_id] is True
    assert any(not flag for cid, flag in chunk_flags.items() if cid != table_chunk_id)


def test_export(indexed, tmp_path):
    db, idx = indexed
    root = tmp_path / "project"
    out = root / "docs/results"
    result = export_report_pack(db, project_root=root, index_dir=idx)
    assert result["output_dir"] == "docs/results"
    payload = json.loads((out / "summary.json").read_text())
    assert len(payload["table_counts"]) == 12 and payload["audit"]["passed"]
    assert payload["kg_summary"]["approved_snapshot_counts"]["assertions"] == 36
    assert payload["retrieval_and_eval"]["active_index"]["embedding_model"] == "local_hash_v1"
    assert "embedding_revision" in payload["retrieval_and_eval"]["active_index"]
    md = (out / "summary.md").read_text()
    assert "evidence_quote" not in md and "## 4. 公开实测曲线质检汇总与逐文件明细" in md
    assert run_audit(db, results_dir=out).passed
    with pytest.raises(FileExistsError):
        export_report_pack(db, project_root=root)
    with pytest.raises(PermissionError):
        export_report_pack(db, root / "src", project_root=root)
    with pytest.raises(PermissionError):
        export_report_pack(db, root.parent / "TensileAgent-Finetune", project_root=root)
    with pytest.raises(NotADirectoryError):
        export_report_pack(db, db)
    alias = tmp_path / "alias"
    alias.mkdir()
    os.link(db, alias / "summary.md")
    with pytest.raises(ValueError, match="database"):
        export_report_pack(db, alias, overwrite=True)
    assert not (alias / "summary.json").exists()
    with sqlite_session(db) as c:
        c.execute(
            "INSERT INTO datasets(dataset_id,name,data_modality,origin,source_uri) VALUES('evil','evil','video_only','real_experiment','/Users/private/file')"
        )
    with pytest.raises(ValueError):
        export_report_pack(db, tmp_path / "bad")
    assert list((tmp_path / "bad").iterdir()) == []


@pytest.mark.parametrize("real_pdf", [False, True])
def test_oa_table(graph, tmp_path, monkeypatch, real_pdf):
    db, doc, save = graph
    claim = doc["assertions"][0]
    papers = tmp_path / "papers"
    papers.mkdir()
    pdf = papers / "fixture.pdf"
    if real_pdf:
        fitz = pytest.importorskip("fitz")
        with fitz.open() as document:
            document.new_page().insert_text((50, 60), "Introduction")
            page = document.new_page()
            page.insert_text((50, 110), "Table 1 Tensile properties")
            for y in (125, 155, 215):
                page.draw_rect(fitz.Rect(48, y, 440, y + 0.8), fill=(0, 0, 0), width=0)
            for y, cells in zip(
                (145, 178, 200),
                [("Material", "UTS (MPa)"), ("PEEK", "95"), ("Steel", "850")],
                strict=True,
            ):
                for x, cell in zip((50, 220), cells, strict=True):
                    page.insert_text((x, y), cell)
            document.save(pdf)
    else:
        pdf.write_bytes(b"layout fixture")

        def layout(data):
            assert data == b"layout fixture"
            return [
                ParsedPage(2, [ParsedTable("Table 1", [["Material", "UTS (MPa)"], ["PEEK", "95"]])])
            ]

        monkeypatch.setattr("tensile_kb.knowledge.chunking.extract_pdf_pages_pymupdf", layout)
    entry = {
        "source_id": "paper",
        "title": "OA fixture",
        "doi": "10.1234/peek",
        "year": 2024,
        "review_status": "human_approved",
        "reviewed_at": "2025-01-01",
        "reviewer": "fixture",
        "license_note": "CC BY",
        "fulltext_allowed": True,
        "local_rel_path": pdf.name,
    }
    ingest_papers(db, dump(tmp_path / "oa.yaml", {"papers": [entry]}), papers_dir=papers)
    with sqlite_session(db, readonly=True) as c:
        (chunk_id,) = c.execute(
            "SELECT chunk_id FROM retrieval_chunks WHERE source_id='paper' AND origin_type='parsed_table'"
        ).fetchone()
    claim.update(
        assertion_kind="literature_claim",
        source_id="paper",
        source_kind="oa_paper",
        evidence_quote="PEEK | 95",
        evidence_locator="Table 1",
        qualifiers={"chunk_id": chunk_id},
    )
    doc["assertions"] = [claim]
    save()
    idx = tmp_path / "index"
    build_index(db, idx, dense_backend="local_hash")
    hit = cli(
        "kg", "query", claim["subject_id"], "--index-dir", idx, "--db", db, "--kg-sources-only"
    )["hits"][0]
    assert (hit["origin_type"], hit["doi"], hit["page_no"], hit["matched_via_kg_chunk"]) == (
        "parsed_table",
        "10.1234/peek",
        2,
        True,
    )
    questions = dump(
        tmp_path / "questions.yaml",
        {
            "eval_set_version": "v1",
            "questions": [
                {
                    "question_id": "q",
                    "query": "UTS PEEK private-query",
                    "gold_source_ids": ["paper"],
                }
            ],
        },
    )
    run = cli("eval", "run", "--eval-set", questions, "--index-dir", idx, "--db", db)
    assert run["top_k"] == 5 and run["hybrid_recall_at_k"] == 1
    out = tmp_path / "report"
    export_report_pack(db, out, index_dir=idx)
    data = (out / "summary.json").read_text()
    latest = json.loads(data)["retrieval_and_eval"]["latest_eval_run"]
    assert latest["run_id"] == run["run_id"] and latest["per_question"][0]["hybrid"] == {
        "numerator": 1,
        "denominator": 1,
    }
    assert "private-query" not in data and "PEEK | 95" not in data
    with sqlite_session(db) as c:
        c.execute("UPDATE knowledge_sources SET review_status='rejected' WHERE source_id='paper'")
    build_index(db, idx, dense_backend="local_hash")
    result = query_kg_and_rag(db, claim["subject_id"], index_dir=idx)
    assert not result["assertions"] and not result["clue_dois"]


def test_mechanical_evidence_pack(tmp_path):
    pytest.importorskip("numpy")
    db = tmp_path / "kb.db"
    real = csv_file(tmp_path / "real.csv", [row(video_path="measured/v.mp4")])
    syn = csv_file(tmp_path / "syn.csv", [row()])
    cli(
        "ingest",
        "visual",
        "--db",
        db,
        "--real-csv",
        real,
        "--synthetic-csv",
        syn,
        "--synthetic-manifest",
        manifest(tmp_path / "manifest.json", syn),
    )
    inputs = tmp_path / "curves"
    inputs.mkdir()
    (inputs / "machine.csv").write_text(
        "strain,stress\n.0005,2\n.001,4\n.0015,6\n.002,8\n.0025,10\n.01,80\n.02,61\n.03,95\n.04,50\n"
    )
    cfg = dump(
        tmp_path / "machine.yaml",
        dict(yaml.safe_load(PEEK.read_text()), strain_method="crosshead_displacement"),
    )
    cli(
        "ingest",
        "curves",
        "--config",
        cfg,
        "--input-dir",
        inputs,
        "--channels-dir",
        tmp_path / "channels",
        "--db",
        db,
    )
    scalar = tmp_path / "scalar.csv"
    scalar.write_text("temperature,strength\n350,95\n")
    cli("ingest", "scalar", "--config", SCALAR, "--file", scalar, "--db", db)
    cli(
        "review",
        "decide",
        REAL,
        "--verdict",
        "invalid",
        "--reviewer",
        "tester",
        "--rationale",
        "checked",
        "--db",
        db,
    )
    out = tmp_path / "results"
    cli("report", "export", "--db", db, "--output-dir", out)
    data = (out / "summary.json").read_text()
    p = json.loads(data)
    assert "normalized_channels_path" not in data
    (curve,) = p["curve_qc"]["records"]
    assert (
        curve["strain_method"] == "crosshead_displacement" and curve["slope_is_apparent_crosshead"]
    )
    assert curve["auto_flags"] == ["curve_pre_peak_load_drop"] and curve[
        "linear_slope_mpa"
    ] == pytest.approx(4000)
    assert (
        p["experiment_summary"]["paired_self_test_count"] == 0
        and p["table_counts"]["experiment_records"] == 3
    )
    assert p["scalar_summary"][0]["count"] == 1 and len(p["ingest_batches"]) == 4
    assert all(len(b["source_sha256"]) == 64 for b in p["ingest_batches"])
    reviews = p["review_summary"]
    assert reviews["real_and_public"]["effective_human_verdicts"]["invalid"] == 1
    assert reviews["synthetic_geometry"]["effective_human_verdicts"]["invalid"] == 0
    assert reviews["synthetic_geometry"]["pending_human_review_count"] == 1
    assert run_audit(db, results_dir=out).passed
    assert CliRunner().invoke(app, ["audit", "--strict", "--db", str(db)]).exit_code == 0


def test_cli(indexed, tmp_path):
    db, idx = indexed
    runner = CliRunner()
    for args in [
        ["kg", "query", "GB/T 228.1", "--index-dir", str(idx)],
        ["report", "export", "--output-dir", str(tmp_path / "pack")],
    ]:
        result = runner.invoke(app, [*args, "--db", str(db), "--json"])
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)
    assert (
        runner.invoke(app, ["kg", "query", "x", "--backend", "bad", "--db", str(db)]).exit_code == 1
    )
    assert (
        runner.invoke(
            app, ["report", "export", "--output-dir", str(tmp_path / "pack"), "--db", str(db)]
        ).exit_code
        == 1
    )
