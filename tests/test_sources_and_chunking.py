import hashlib
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from tensile_kb.cli import app

SEED = Path("data/standards/standards_seed.yaml")
APPROVED = {"review_status": "human_approved", "reviewer": "A", "reviewed_at": "2026-01-01"}
PAPER = {
    "source_id": "p",
    "title": "Paper",
    "doi": " 10.1/Test ",
    "year": 2024,
    "manual_summary": "Summary",
}


def invoke(*args, ok=True):
    result = CliRunner().invoke(app, list(map(str, args)))
    if ok:
        assert result.exit_code == 0, (result.output, result.exception)
    else:
        assert result.exit_code == 1, (result.output, result.exception)
    return result.output


def rows(db, query):
    with sqlite3.connect(db) as con:
        return con.execute(query).fetchall()


def snapshot(tmp, kind, entries, *args, ok=True):
    file = tmp / "input.yaml"
    file.write_text(yaml.safe_dump({kind: entries}))
    option = "--manifest" if kind == "papers" else "--file"
    return invoke("ingest", kind, option, file, "--db", tmp / "db", "--json", *args, ok=ok)


def test_standards_snapshot(tmp_path):
    t = tmp_path
    db = t / "db"
    invoke("ingest", "standards", "--db", db)
    assert rows(db, "select count(*) from knowledge_sources") == [(9,)]
    assert rows(db, "select * from retrieval_chunks") == []
    invoke("audit", "--strict", "--db", db)
    a, b, c = yaml.safe_load(SEED.read_text())["standards"][:3]
    a.update(APPROVED)
    c.update(review_status="rejected")
    for _ in range(2):
        snapshot(t, "standards", [a, b, c])
        assert (
            rows(db, "select source_id,fulltext_allowed,origin_type from retrieval_chunks")
            == [(a["source_id"], 0, "manual_summary")] * 2
        )
    assert json.loads(snapshot(t, "standards", [a, b, c], "--include-draft"))["warnings"]
    assert rows(db, "select distinct source_id from retrieval_chunks order by 1") == sorted(
        [(a["source_id"],), (b["source_id"],)]
    )
    snapshot(t, "standards", [b])
    assert rows(db, "select source_id from knowledge_sources") == [(b["source_id"],)]
    assert not rows(db, "select * from retrieval_chunks")


@pytest.mark.parametrize(
    "bad",
    [
        {"fulltext_allowed": True},
        {"local_rel_path": "s.pdf"},
        {"review_status": "human_approved"},
        {"source_id": "other"},
        {"standard_code": "other"},
    ],
)
def test_invalid_standards(tmp_path, bad):
    invoke("init-db", "--db", tmp_path / "db")
    item = yaml.safe_load(SEED.read_text())["standards"][0]
    snapshot(tmp_path, "standards", [item, item | bad], ok=False)
    assert not rows(tmp_path / "db", "select * from knowledge_sources")


@pytest.mark.parametrize(
    "bad",
    [
        {"fulltext_allowed": True, "local_rel_path": "p.pdf"},
        *[{"local_rel_path": p} for p in ("../p", "/p", "C:/p", "a//b", "a /b", "p ")],
        {"source_id": " p"},
        {"expected_sha256": "0" * 64},
    ],
)
def test_invalid_manifest(tmp_path, bad):
    snapshot(tmp_path, "papers", [PAPER | bad], ok=False)


def test_license_and_provenance(tmp_path):
    t = tmp_path
    a, b = t / "a", t / "b"
    a.mkdir()
    b.mkdir()
    (b / "p.pdf").write_bytes(b"not a PDF")
    entry = PAPER | APPROVED | {"local_rel_path": "p.pdf"}
    args = ("--papers-dir", a, "--extra-dir", b)
    snapshot(t, "papers", [entry], *args)
    assert rows(t / "db", "select local_rel_path,file_sha256,doi from knowledge_sources") == [
        ("p.pdf", hashlib.sha256(b"not a PDF").hexdigest(), "10.1/test")
    ]
    assert rows(t / "db", "select content,origin_type from retrieval_chunks") == [
        ("Summary", "manual_summary")
    ]
    snapshot(t, "papers", [entry | {"source_id": "q"}], *args, ok=False)
    snapshot(t, "papers", [entry, entry | {"source_id": "q"}], *args, ok=False)
    snapshot(t, "papers", [entry | {"expected_sha256": "0" * 64}], *args, ok=False)
    # Missing local_rel_path fails closed even when fulltext_allowed=False.
    snapshot(t, "papers", [entry | {"local_rel_path": "missing.pdf"}], *args, ok=False)
    # Two distinct files under different roots sharing the same relative path are ambiguous.
    (a / "p.pdf").touch()
    assert "ambiguous local_rel_path" in snapshot(t, "papers", [entry], *args, ok=False)
    (a / "p.pdf").unlink()
    (a / "p.pdf").symlink_to(b / "p.pdf")
    snapshot(t, "papers", [entry], *args, ok=False)


@pytest.mark.parametrize("kind", ["papers", "standards"])
def test_kg_snapshot_rollback(tmp_path, kind):
    t = tmp_path
    a, b = yaml.safe_load(SEED.read_text())["standards"][:2]
    if kind == "papers":
        a, b = PAPER, PAPER | {"doi": "another", "source_id": "q"}
    a = a | APPROVED
    snapshot(t, kind, [a, b])
    with sqlite3.connect(t / "db") as con:
        con.execute(
            "insert into kg_entities(entity_id,category,canonical_name) values('a','material_process','A')"
        )
        con.execute(
            """insert into kg_assertions(assertion_id,subject_id,predicate,object_id,assertion_kind,source_kind,source_id,evidence_locator,evidence_quote,review_status,reviewer)
                     values('k','a','is','a',?,?,?,'section','quote','human_approved','r')""",
            (
                "standard_rule" if kind == "standards" else "literature_claim",
                "standard_summary" if kind == "standards" else "oa_paper",
                a["source_id"],
            ),
        )
    before = rows(t / "db", "select * from knowledge_sources")
    chunks = rows(t / "db", "select * from retrieval_chunks")
    for changes in (
        [],
        [a | {"review_status": "draft_unverified"}],
        [a | {"review_status": "rejected"}],
    ):
        snapshot(t, kind, [b | {"title": "Changed"}, *changes], ok=False)
        assert rows(t / "db", "select * from knowledge_sources") == before
        assert rows(t / "db", "select * from retrieval_chunks") == chunks
    if kind == "standards":
        snapshot(t, kind, [a | {"standard_version": "2099"}, b], ok=False)
        assert rows(t / "db", "select * from knowledge_sources") == before
    if kind == "papers":
        archive = t / "archive"
        archive.mkdir()
        (archive / "p.pdf").touch()
        snapshot(t, kind, [a | {"local_rel_path": "p.pdf"}], "--papers-dir", archive, ok=False)
        snapshot(t, kind, [a | {"doi": "10.9/changed"}], ok=False)
        assert rows(t / "db", "select * from knowledge_sources") == before


def test_cross_kind_and_rejected_audit(tmp_path):
    t = tmp_path
    a = yaml.safe_load(SEED.read_text())["standards"][0] | APPROVED
    snapshot(t, "standards", [a])
    snapshot(t, "papers", [PAPER | {"source_id": a["source_id"]}], ok=False)
    snapshot(t, "papers", [PAPER])
    snapshot(t, "standards", [a | {"source_id": "p"}], ok=False)
    with sqlite3.connect(t / "db") as con:
        con.execute(
            "update knowledge_sources set review_status='rejected' where source_kind='standard_summary'"
        )
    assert "[FAIL] zero_rejected_source_chunks" in invoke(
        "audit", "--db", t / "db", "--strict", ok=False
    )


@pytest.mark.rag
def test_real_pdf(tmp_path):
    fitz = pytest.importorskip("fitz")
    t = tmp_path
    archive = t / "oa"
    archive.mkdir()
    pdf = archive / "peek.pdf"
    caption = "Table 1 Mechanical properties of PEEK specimens"
    note = "* Measured by 2D-DIC"
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((50, 60), "1. Introduction")
        page.insert_text((50, 100), "Tensile testing of PEEK.")
        page = doc.new_page()
        page.insert_text((50, 60), "2.1 Tensile Results")
        page.insert_text((50, 95), "Measured strength is summarized below.")
        page.insert_text((50, 130), caption)
        for y in (145, 175, 235):
            page.draw_rect(fitz.Rect(48, y, 440, y + 0.8), fill=(0, 0, 0), width=0)
        for y, row in zip(
            (166, 196, 223),
            [
                ("Specimen", "Modulus (GPa)", "UTS (MPa)"),
                ("PEEK-A", "3.6", "90"),
                ("PEEK-B", "3.7", "91"),
            ],
        ):
            for x, cell in zip((50, 175, 320), row):
                page.insert_text((x, y), cell)
        page.insert_text((50, 256), note)
        doc.save(pdf)
    entry = (
        PAPER
        | APPROVED
        | {"fulltext_allowed": True, "license_note": "CC-BY-4.0", "local_rel_path": "peek.pdf"}
    )
    for _ in range(2):
        snapshot(t, "papers", [entry], "--papers-dir", archive)
        assert rows(
            t / "db", "select fulltext_allowed,local_rel_path,file_sha256 from knowledge_sources"
        ) == [(1, "peek.pdf", hashlib.sha256(pdf.read_bytes()).hexdigest())]
        prose = rows(
            t / "db",
            "select section_path,page_no,content from retrieval_chunks where origin_type='parsed_text' order by chunk_index",
        )
        assert prose == [
            ("1. Introduction", 1, "Tensile testing of PEEK."),
            ("2.1 Tensile Results", 2, "Measured strength is summarized below."),
        ]
        [(section, page, table)] = rows(
            t / "db",
            "select section_path,page_no,content from retrieval_chunks where origin_type='parsed_table'",
        )
        assert (section, page) == ("2.1 Tensile Results", 2)
        assert all(
            s in table
            for s in [
                caption,
                "| Specimen | Modulus (GPa) | UTS (MPa) |",
                "| PEEK-A | 3.6 | 90 |",
                "| PEEK-B | 3.7 | 91 |",
                note,
            ]
        )
    # A fresh process loads fitz for the first time; dependency banners must not break JSON.
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "tensile_kb.cli",
            "ingest",
            "papers",
            "--manifest",
            str(t / "input.yaml"),
            "--db",
            str(t / "db"),
            "--papers-dir",
            str(archive),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(result.stdout)["chunks"] == 3
    invoke("audit", "--strict", "--db", t / "db")


def test_configured_extra_directory_and_parse_rollback(tmp_path, monkeypatch):
    from tensile_kb.knowledge import chunking

    t = tmp_path
    archive = t / "archive"
    archive.mkdir()
    pdf = archive / "paper.pdf"
    pdf.write_bytes(b"original bytes")
    config = t / "sources.yaml"
    config.write_text(
        yaml.safe_dump({"external_sources": {"oa_papers_extra_dirs": [str(archive)]}})
    )
    monkeypatch.setenv("TKB_SOURCES_CONFIG", str(config))
    calls = []

    def fail_parse(data):
        calls.append(data)
        raise ValueError("malformed PDF")

    monkeypatch.setattr(chunking, "extract_pdf_pages_pymupdf", fail_parse)
    entry = PAPER | APPROVED | {"local_rel_path": "paper.pdf"}
    snapshot(t, "papers", [entry])
    assert calls == []
    assert rows(t / "db", "select local_rel_path from knowledge_sources") == [("paper.pdf",)]
    other = entry | {
        "source_id": "q",
        "doi": "other",
        "fulltext_allowed": True,
        "license_note": "CC0",
    }
    snapshot(t, "papers", [entry | {"manual_summary": "Changed"}, other], ok=False)
    assert calls == [b"original bytes"]
    assert rows(t / "db", "select content from retrieval_chunks") == [("Summary",)]
    assert list(archive.iterdir()) == [pdf]
    assert pdf.read_bytes() == b"original bytes"
    snapshot(t, "papers", [entry | {"manual_summary": None}])
    assert not rows(t / "db", "select * from retrieval_chunks")


def test_chunk_document():
    from tensile_kb.knowledge.chunking import ParsedPage, ParsedTable, chunk_document

    table = ParsedTable("Table 1", [["ID", "UTS (MPa)"], ["A", "10"]], "* DIC")
    pages = [
        ParsedPage(1, ["1 引言", "Alpha. Bravo. Charlie. Delta. Echo."]),
        ParsedPage(2, ["2.1 Results", table]),
    ]
    chunks = chunk_document("p", pages, "PEEK", max_chars=20, overlap_chars=7)
    assert len(chunks) >= 4
    assert chunks[0].section_path == "1 引言"
    assert all(len(c.content) <= 20 for c in chunks[:-1])
    assert chunks[0].content.split()[-1] in chunks[1].content
    last = chunks[-1]
    assert (last.page_no, last.section_path, last.origin_type) == (2, "2.1 Results", "parsed_table")
    assert all(x in last.content for x in ["Table 1", "| ID | UTS (MPa) |", "| A | 10 |", "* DIC"])
    for i, c in enumerate(chunks):
        assert c.chunk_id == f"p::pymupdf_v1::{i:04d}"
        assert c.content_sha256 == hashlib.sha256(c.content.encode()).hexdigest()
