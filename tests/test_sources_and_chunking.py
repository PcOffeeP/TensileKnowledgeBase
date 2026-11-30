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
        {"fulltext_allowed": False, "local_rel_path": "p.pdf"},
        {"fulltext_allowed": False, "expected_sha256": "0" * 64},
        *[
            {"fulltext_allowed": True, "license_note": "CC-BY-4.0", "local_rel_path": p}
            for p in ("../p", "/p", "C:/p", "a//b", "a /b", "p ")
        ],
        {"source_id": " p"},
        {"fulltext_allowed": True, "license_note": "CC-BY-4.0", "local_rel_path": "p.pdf", "expected_sha256": "0" * 64},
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
    # Unlicensed entry stores metadata + manual_summary with zero file I/O.
    unlicensed = PAPER | APPROVED
    args = ("--papers-dir", a, "--extra-dir", b)
    snapshot(t, "papers", [unlicensed], *args)
    assert rows(t / "db", "select local_rel_path,file_sha256,doi from knowledge_sources") == [
        (None, None, "10.1/test")
    ]
    assert rows(t / "db", "select content,origin_type from retrieval_chunks") == [
        ("Summary", "manual_summary")
    ]
    # Licensed draft entry verifies file lookup & SHA-256 without parsing chunks.
    licensed_draft = PAPER | {
        "fulltext_allowed": True,
        "license_note": "CC-BY-4.0",
        "local_rel_path": "p.pdf",
    }
    snapshot(t, "papers", [licensed_draft], *args)
    assert rows(t / "db", "select local_rel_path,file_sha256,doi from knowledge_sources") == [
        ("p.pdf", hashlib.sha256(b"not a PDF").hexdigest(), "10.1/test")
    ]
    assert not rows(t / "db", "select * from retrieval_chunks")
    snapshot(t, "papers", [licensed_draft | {"source_id": "q"}], *args, ok=False)
    snapshot(t, "papers", [licensed_draft, licensed_draft | {"source_id": "q"}], *args, ok=False)
    snapshot(t, "papers", [licensed_draft | {"expected_sha256": "0" * 64}], *args, ok=False)
    snapshot(t, "papers", [licensed_draft | {"local_rel_path": "missing.pdf"}], *args, ok=False)
    # Two distinct files under different roots sharing the same relative path are ambiguous.
    (a / "p.pdf").touch()
    assert "ambiguous local_rel_path" in snapshot(t, "papers", [licensed_draft], *args, ok=False)
    (a / "p.pdf").unlink()
    (a / "p.pdf").symlink_to(b / "p.pdf")
    snapshot(t, "papers", [licensed_draft], *args, ok=False)


@pytest.mark.parametrize("kind", ["papers", "standards"])
@pytest.mark.parametrize("assertion_status", ["human_approved", "draft_unverified"])
def test_kg_snapshot_rollback(tmp_path, kind, assertion_status):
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
                     values('k','a','is','a',?,?,?,'section','quote',?,?)""",
            (
                "standard_rule" if kind == "standards" else "literature_claim",
                "standard_summary" if kind == "standards" else "oa_paper",
                a["source_id"],
                assertion_status,
                "r" if assertion_status == "human_approved" else None,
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
        snapshot(
            t,
            kind,
            [a | {"fulltext_allowed": True, "license_note": "CC0", "local_rel_path": "p.pdf"}],
            "--papers-dir",
            archive,
            ok=False,
        )
        snapshot(t, kind, [a | {"doi": "10.9/changed"}], ok=False)
        assert rows(t / "db", "select * from knowledge_sources") == before


def test_cross_kind_draft_isolation_and_audit(tmp_path):
    from tensile_kb.db.connection import sqlite_session
    from tensile_kb.knowledge import fetch_formal_retrieval_chunks

    t = tmp_path
    a, b = yaml.safe_load(SEED.read_text())["standards"][:2]
    a = a | APPROVED
    # Dev preview ingests draft standard chunks; subsequent formal paper ingest leaves them in table,
    # so formal corpus query MUST exclude them AND strict audit MUST fail until draft chunks are cleared.
    snapshot(t, "standards", [a, b], "--include-draft")
    snapshot(t, "papers", [PAPER | APPROVED])
    with sqlite_session(t / "db", readonly=True) as conn:
        formal_ids = {r["source_id"] for r in fetch_formal_retrieval_chunks(conn)}
    assert formal_ids == {a["source_id"], PAPER["source_id"]}
    assert "[FAIL] zero_unapproved_source_chunks" in invoke(
        "audit", "--db", t / "db", "--strict", ok=False
    )
    # Re-ingesting standards formally removes draft chunks and restores strict audit PASS.
    snapshot(t, "standards", [a, b])
    invoke("audit", "--db", t / "db", "--strict")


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
    entry = PAPER | APPROVED
    snapshot(t, "papers", [entry])
    assert calls == []
    assert rows(t / "db", "select local_rel_path from knowledge_sources") == [(None,)]
    other = entry | {
        "source_id": "q",
        "doi": "other",
        "fulltext_allowed": True,
        "license_note": "CC0",
        "local_rel_path": "paper.pdf",
    }
    snapshot(t, "papers", [entry | {"manual_summary": "Changed"}, other], ok=False)
    assert calls == [b"original bytes"]
    assert rows(t / "db", "select content from retrieval_chunks") == [("Summary",)]
    assert list(archive.iterdir()) == [pdf]
    assert pdf.read_bytes() == b"original bytes"
    snapshot(t, "papers", [entry | {"manual_summary": None}])
    assert not rows(t / "db", "select * from retrieval_chunks")


def test_chunk_document_and_numeric_leading_prose():
    from tensile_kb.knowledge.chunking import ParsedPage, ParsedTable, chunk_document

    table = ParsedTable("Table 1", [["ID", "UTS (MPa)"], ["A", "10"]], "* DIC")
    pages = [
        ParsedPage(
            1,
            [
                "1 引言",
                "3 specimens failed at 90 MPa.",
                "10 specimens were tested at room temperature.",
                "2.5 mm/min crosshead speed was used",
                "1. Specimens were tested at 23 °C.",
                "3 组试样在 90 MPa 下断裂",
                "5 兆帕时出现裂纹",
            ],
        ),
        ParsedPage(2, ["2.1 Results", table]),
    ]
    chunks = chunk_document("p", pages, "PEEK", max_chars=80, overlap_chars=15)
    prose_chunks = [c for c in chunks if c.origin_type == "parsed_text"]
    joined_prose = " ".join(c.content for c in prose_chunks)
    assert all(c.section_path == "1 引言" for c in prose_chunks)
    for sentence in (
        "3 specimens failed at 90 MPa.",
        "10 specimens were tested at room temperature.",
        "2.5 mm/min crosshead speed was used",
        "1. Specimens were tested at 23 °C.",
        "3 组试样在 90 MPa 下断裂",
        "5 兆帕时出现裂纹",
    ):
        assert sentence in joined_prose
    last = chunks[-1]
    assert (last.page_no, last.section_path, last.origin_type) == (2, "2.1 Results", "parsed_table")
    assert all(x in last.content for x in ["Table 1", "| ID | UTS (MPa) |", "| A | 10 |", "* DIC"])
    for i, c in enumerate(chunks):
        assert c.chunk_id == f"p::pymupdf_v1::{i:04d}"
        assert c.content_sha256 == hashlib.sha256(c.content.encode()).hexdigest()


@pytest.mark.rag
def test_pymupdf_mixed_font_wrapped_sparse_and_stacked_tables(tmp_path):
    fitz = pytest.importorskip("fitz")
    from tensile_kb.knowledge.chunking import chunk_document, extract_pdf_pages_pymupdf

    pdf = tmp_path / "complex_tables.pdf"
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((50, 50), "2.1 Mechanical Comparison")
        page.insert_text((50, 75), "3 specimens failed at 90 MPa.")
        # Table 1: tight caption right above top rule, mixed font size (11pt + 24pt),
        # wrapped specimen cell ("PEEK" / "reinforced"), AND an independent sparse row ("PEEK-B | |").
        page.insert_text((50, 113), "Table 1 Tensile results", fontsize=11)
        for y in (115, 145, 255):
            page.draw_line((48, y), (440, y))
        for x, h in zip((50, 175, 320), ("Specimen", "Modulus (GPa)", "UTS (MPa)")):
            page.insert_text((x, 136), h, fontsize=11)
        # Row 1: mixed font sizes sharing exact baseline y=170
        page.insert_text((50, 170), "PEEK-A", fontsize=11)
        page.insert_text((175, 170), "3.6", fontsize=24)
        page.insert_text((320, 170), "90", fontsize=11)
        # Row 2: independent sparse row with blank measurements at normal 28pt row spacing (y=198)
        page.insert_text((50, 198), "PEEK-B", fontsize=11)
        # Row 3: wrapped two-line specimen name at y=226 + tight 14pt wrap at y=240
        page.insert_text((50, 226), "PEEK", fontsize=11)
        page.insert_text((175, 226), "4.1", fontsize=11)
        page.insert_text((320, 226), "115", fontsize=11)
        page.insert_text((50, 240), "reinforced", fontsize=11)
        # Footnote + nearby prose tightly below bottom rule (same vertical neighborhood as last row)
        page.insert_text((50, 267), "* Note: room temperature", fontsize=10)
        page.insert_text((50, 282), "All specimens met gauge alignment criteria.", fontsize=10)

        # Table 2: identical horizontal bounds stacked below Table 1 -> must yield 2 tables, not 4.
        page.insert_text((50, 320), "Table 2 Strain summary", fontsize=11)
        for y in (330, 360, 415):
            page.draw_line((48, y), (440, y))
        for x, h in zip((50, 175, 320), ("Specimen", "Elongation (%)", "Method")):
            page.insert_text((x, 351), h, fontsize=11)
        for x, val in zip((50, 175, 320), ("PEEK-A", "18.5", "2D-DIC")):
            page.insert_text((x, 385), val, fontsize=11)
        doc.save(pdf)

    chunks = chunk_document("complex", extract_pdf_pages_pymupdf(pdf), "高分子")
    tables = [c for c in chunks if c.origin_type == "parsed_table"]
    prose = [c for c in chunks if c.origin_type == "parsed_text"]
    joined_prose = " ".join(c.content for c in prose)
    assert len(tables) == 2
    assert "3 specimens failed at 90 MPa." in joined_prose
    assert "All specimens met gauge alignment criteria." in joined_prose
    assert "Table 1 Tensile results" in tables[0].content
    assert "| PEEK-A | 3.6 | 90 |" in tables[0].content
    assert "| PEEK-B |  |  |" in tables[0].content
    assert "| PEEK reinforced | 4.1 | 115 |" in tables[0].content
    assert "* Note: room temperature" in tables[0].content
    assert "Table 2 Strain summary" in tables[1].content
    assert "| PEEK-A | 18.5 | 2D-DIC |" in tables[1].content


@pytest.mark.rag
def test_pymupdf_two_column_reading_order_and_partitioned_tables(tmp_path):
    fitz = pytest.importorskip("fitz")
    from tensile_kb.knowledge.chunking import chunk_document, extract_pdf_pages_pymupdf

    pdf = tmp_path / "two_col.pdf"
    with fitz.open() as doc:
        page = doc.new_page()  # 595 x 842
        # Left column: 1. Introduction (top), 2. Results (bottom)
        page.insert_text((40, 80), "1. Introduction", fontsize=12)
        page.insert_text((40, 105), "Background tensile behavior of PEEK.", fontsize=10)
        page.insert_text((40, 300), "2. Results", fontsize=12)
        page.insert_text((40, 325), "Left column starts tensile results.", fontsize=10)
        # Right column top: continues 2. Results (must NOT be assigned to 1. Introduction!)
        page.insert_text((320, 80), "Right column continues tensile results.", fontsize=10)

        # Page 2: Table 1 has single-cell un-splittable header/body (0 cuts -> skipped),
        # stacked above valid Table 2 with intervening caption -> Table 2 must NOT bridge Table 1 rules.
        p2 = doc.new_page()
        p2.insert_text((50, 70), "Table 1 Degenerate block", fontsize=11)
        for y in (80, 105, 145):
            p2.draw_line((48, y), (440, y))
        p2.insert_text((50, 98), "OnlyOneHeader", fontsize=11)
        p2.insert_text((50, 130), "OnlyOneCell", fontsize=11)
        p2.insert_text((50, 180), "Table 2 Valid table", fontsize=11)
        for y in (190, 220, 270):
            p2.draw_line((48, y), (440, y))
        for x, h in zip((50, 200), ("Sample", "UTS (MPa)")):
            p2.insert_text((x, 212), h, fontsize=11)
        for x, v in zip((50, 200), ("CF-1", "180")):
            p2.insert_text((x, 248), v, fontsize=11)
        doc.save(pdf)

    chunks = chunk_document("two_col", extract_pdf_pages_pymupdf(pdf), "高分子")
    by_text = {c.content: c.section_path for c in chunks}
    assert any(
        "Background tensile behavior of PEEK." in text and sec == "1. Introduction"
        for text, sec in by_text.items()
    )
    assert any(
        "Left column starts tensile results." in text
        and "Right column continues tensile results." in text
        and sec == "2. Results"
        for text, sec in by_text.items()
    )
    p2_tables = [c for c in chunks if c.page_no == 2 and c.origin_type == "parsed_table"]
    assert len(p2_tables) == 1
    assert "Table 2 Valid table" in p2_tables[0].content
    assert "| CF-1 | 180 |" in p2_tables[0].content


@pytest.mark.rag
def test_pymupdf_two_line_unit_header_three_line_wrap_and_two_row_sparse(tmp_path):
    fitz = pytest.importorskip("fitz")
    from tensile_kb.knowledge.chunking import chunk_document, extract_pdf_pages_pymupdf

    pdf = tmp_path / "header_and_wrap.pdf"
    with fitz.open() as doc:
        # Page 1: 3-column table where header row 2 only has units in cols 2 & 3 (must keep 3 cols!),
        # plus a 3-line wrapped cell ("PEEK" / "carbon" / "fiber").
        p1 = doc.new_page()
        p1.insert_text((50, 60), "Table 1 Three-column units", fontsize=11)
        for y in (70, 112, 230):
            p1.draw_line((48, y), (440, y))
        for x, h in zip((50, 180, 320), ("Specimen", "Modulus", "UTS")):
            p1.insert_text((x, 86), h, fontsize=11)
        for x, u in zip((180, 320), ("(GPa)", "(MPa)")):
            p1.insert_text((x, 102), u, fontsize=11)
        for x, v in zip((50, 180, 320), ("PEEK-A", "3.6", "90")):
            p1.insert_text((x, 134), v, fontsize=11)
        for x, v in zip((50, 180, 320), ("PEEK", "4.5", "120")):
            p1.insert_text((x, 162), v, fontsize=11)
        p1.insert_text((50, 176), "carbon", fontsize=11)
        p1.insert_text((50, 190), "fiber", fontsize=11)

        # Page 2: 2-row table where last row is tightly spaced sparse "PEEK-B |" (no typical_step -> must stay separate!).
        p2 = doc.new_page()
        p2.insert_text((50, 60), "Table 2 Sparse two-row", fontsize=11)
        for y in (70, 100, 160):
            p2.draw_line((48, y), (440, y))
        for x, h in zip((50, 220), ("Specimen", "UTS (MPa)")):
            p2.insert_text((x, 90), h, fontsize=11)
        for x, v in zip((50, 220), ("PEEK-A", "90")):
            p2.insert_text((x, 122), v, fontsize=11)
        p2.insert_text((50, 136), "PEEK-B", fontsize=11)
        doc.save(pdf)

    chunks = chunk_document("hw", extract_pdf_pages_pymupdf(pdf), "高分子")
    t1 = next(c for c in chunks if c.page_no == 1 and c.origin_type == "parsed_table")
    assert "| Specimen | Modulus (GPa) | UTS (MPa) |" in t1.content
    assert "| PEEK-A | 3.6 | 90 |" in t1.content
    assert "| PEEK carbon fiber | 4.5 | 120 |" in t1.content
    t2 = next(c for c in chunks if c.page_no == 2 and c.origin_type == "parsed_table")
    assert "| PEEK-A | 90 |" in t2.content
    assert "| PEEK-B |  |" in t2.content


@pytest.mark.rag
def test_pymupdf_bare_english_headings_multiline_caption_and_four_rule_table(tmp_path):
    fitz = pytest.importorskip("fitz")
    from tensile_kb.knowledge.chunking import ParsedPage, chunk_document, extract_pdf_pages_pymupdf

    # 1) Bare-number canonical English headings ("1 Introduction", "2 Results") are recognized
    # without misclassifying numeric-leading prose.
    pages = [
        ParsedPage(1, ["1 Introduction", "PEEK overview.", "2 Results", "3 specimens failed at 90 MPa."])
    ]
    c_eng = chunk_document("eng", pages, "高分子")
    assert [(c.section_path, c.content) for c in c_eng] == [
        ("1 Introduction", "PEEK overview."),
        ("2 Results", "3 specimens failed at 90 MPa."),
    ]

    # 2) Multiline caption + multiline footnote stay attached to table chunk; 4-rule table defers
    # to PyMuPDF fallback without truncating the second body row.
    pdf = tmp_path / "multiline_and_four_rule.pdf"
    with fitz.open() as doc:
        p1 = doc.new_page()
        p1.insert_text((50, 62), "Table 1 Tensile properties of PEEK", fontsize=10)
        p1.insert_text((50, 75), "after conditioning at 80 C for 24 h", fontsize=10)
        for y in (85, 112, 160):
            p1.draw_line((48, y), (440, y))
        for x, h in zip((50, 220), ("Specimen", "UTS (MPa)")):
            p1.insert_text((x, 102), h, fontsize=10)
        for x, v in zip((50, 220), ("PEEK-1", "95 (2.1)")):
            p1.insert_text((x, 138), v, fontsize=10)
        p1.insert_text((50, 174), "* Note: mean of five tests;", fontsize=10)
        p1.insert_text((50, 187), "parentheses indicate standard deviations", fontsize=10)

        # Page 2: 4 horizontal rules (extra mid-body separator) -> fallback preserves both rows.
        p2 = doc.new_page()
        p2.insert_text((50, 50), "Table 2 Four-rule layout", fontsize=10)
        for y in (62, 92, 122, 152):
            p2.draw_line((48, y), (440, y))
        for x, h in zip((50, 220), ("Specimen", "UTS (MPa)")):
            p2.insert_text((x, 82), h, fontsize=10)
        for x, v in zip((50, 220), ("PEEK-A", "90")):
            p2.insert_text((x, 112), v, fontsize=10)
        for x, v in zip((50, 220), ("PEEK-B", "95")):
            p2.insert_text((x, 142), v, fontsize=10)
        doc.save(pdf)

    chunks = chunk_document("m4", extract_pdf_pages_pymupdf(pdf), "高分子")
    t1 = next(c for c in chunks if c.page_no == 1 and c.origin_type == "parsed_table")
    assert "after conditioning at 80 C for 24 h" in t1.content
    assert "parentheses indicate standard deviations" in t1.content
    p1_prose = [c for c in chunks if c.page_no == 1 and c.origin_type == "parsed_text"]
    assert not any("conditioning" in c.content or "parentheses" in c.content for c in p1_prose)
    t2 = next(c for c in chunks if c.page_no == 2 and c.origin_type == "parsed_table")
    assert "PEEK-A" in t2.content and "PEEK-B" in t2.content
