import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tensile_kb.audit import run_audit
from tensile_kb.cli import app
from tensile_kb.db.connection import init_database, sqlite_session
from tensile_kb.retrieval.eval import EvalSetContract, export_eval_report, run_eval, show_eval_run
from tensile_kb.retrieval.index import build_index, get_index_status
from tensile_kb.retrieval.search import search
from tensile_kb.retrieval.tokenizer import tokenize


def test_cli_import_does_not_probe_heavy_packages():
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
class Guard:
    def find_spec(self, name, *args):
        if name in {'chromadb','sentence_transformers','jieba','rank_bm25','numpy','neo4j'}:
            raise AssertionError(name)
sys.meta_path.insert(0, Guard())
import tensile_kb.cli
""",
        ],
        check=True,
    )


def test_terms():
    assert tokenize(
        "按GB/T 228.1测定 GB/T228.1 aniso2 ASTM D3039/D3039M ISO 527-2 PEEK-CF20 Rp0.2 2D-DIC "
        "(10.1016/j.addma.2024.104001) https://doi.org/10.1016/S0142-1123(96)00090-5. 拉伸"
    ) == [
        "按",
        "gb/t-228.1",
        "测",
        "定",
        "测定",
        "gb/t-228.1",
        "aniso2",
        "astm-d3039/d3039m",
        "iso-527-2",
        "peek-cf20",
        "rp0.2",
        "2d-dic",
        "10.1016/j.addma.2024.104001",
        "10.1016/s0142-1123(96)00090-5",
        "拉",
        "伸",
        "拉伸",
    ]


@pytest.fixture
def corpus(tmp_path):
    db, idx = tmp_path / "test.db", tmp_path / "index"
    init_database(db)
    with sqlite_session(db) as conn:
        for i in range(8):
            conn.execute(
                "INSERT INTO knowledge_sources(source_id,source_kind,title,doi,review_status,reviewer,reviewed_at) VALUES (?,'oa_paper','paper',?,?,'human','today')",
                (
                    f"s{i}",
                    f"10.1234/{i}",
                    ("human_approved" if i < 6 else ["draft_unverified", "rejected"][i - 6]),
                ),
            )
            content = "load " + ("ASTM D3039/D3039M PEEK-CF20 10.1234/cf" if i == 0 else "steel")
            for j in range(5 if i == 0 else 1):
                conn.execute(
                    "INSERT INTO retrieval_chunks(chunk_id,source_id,chunk_index,origin_type,content,content_sha256,chunker_version,material_class,page_no,section_path) VALUES (?,?,?,'manual_summary',?,?,'1',?,2,'methods')",
                    (
                        f"c{i}-{j}",
                        f"s{i}",
                        j,
                        content,
                        hashlib.sha256(content.encode()).hexdigest(),
                        "polymer" if i == 0 else "metal",
                    ),
                )
    return db, idx


def test_generation(corpus, monkeypatch):
    db, idx = corpus
    m = build_index(db, idx, dense_backend="local_hash")
    assert m["source_ids"] == [f"s{i}" for i in range(6)]
    before = set(idx.iterdir())
    with monkeypatch.context() as patch:
        patch.setattr("tensile_kb.retrieval.index.write_dense", lambda *args: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            build_index(db, idx, dense_backend="local_hash")
    assert set(idx.iterdir()) == before
    assert get_index_status(db, idx)["generation_id"] == m["generation_id"]
    for term in ["ASTM D3039/D3039M", "PEEK-CF20", "10.1234/cf"]:
        bm25_rows = search(db, term, idx, mode="bm25", top_k=20)
        assert [r["chunk_id"] for r in bm25_rows] == [f"c0-{i}" for i in range(5)]
        assert bm25_rows[0]["bm25_rank"] == 1 and bm25_rows[0]["dense_rank"] is None
        hybrid_rows = search(db, term, idx, mode="hybrid", top_k=20)
        assert hybrid_rows[0]["rrf_score"] == 2 / 61
        assert (hybrid_rows[0]["title"], hybrid_rows[0]["page_no"], hybrid_rows[0]["section_path"]) == (
            "paper",
            2,
            "methods",
        )
    # BM25-only search MUST NOT initialize or invoke the dense scorer (works even without chromadb/model).
    with monkeypatch.context() as patch:
        patch.setattr(
            "tensile_kb.retrieval.search.scorer",
            lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("dense scorer called")),
        )
        assert search(db, "PEEK-CF20", idx, mode="bm25")[0]["chunk_id"] == "c0-0"
    for mode in ["bm25", "dense", "hybrid"]:
        rows = search(
            db,
            "steel",
            idx,
            mode=mode,
            material_class="metal",
            source_kind="oa_paper",
            origin_type="manual_summary",
        )
        assert rows and all(r["material_class"] == "metal" for r in rows)
        assert not search(db, "steel", idx, mode=mode, source_kind="standard_summary")
        assert not search(db, "steel", idx, mode=mode, origin_type="parsed_text")
    # Mutating chunk content without updating content_sha256 MUST still trigger staleness!
    with sqlite_session(db) as conn:
        conn.execute("UPDATE retrieval_chunks SET content='ceramic' WHERE chunk_id='c1-0'")
    assert get_index_status(db, idx)["is_stale"]
    with pytest.raises(ValueError, match="stale"):
        search(db, "steel", idx, mode="bm25")
    with pytest.raises(ValueError, match="stale"):
        run_eval(db, questions(), idx)
    with sqlite_session(db) as conn:
        conn.execute("UPDATE knowledge_sources SET review_status='rejected'")
    with pytest.raises(ValueError, match="empty"):
        build_index(db, idx, dense_backend="local_hash")


def test_rrf_disjoint_first_places(corpus):
    db, idx = corpus
    with sqlite_session(db) as conn:
        conn.execute(
            "UPDATE retrieval_chunks SET content=CASE WHEN chunk_id='c1-0' THEN 'rare' ELSE 'common' END"
        )
    build_index(db, idx, dense_backend="local_hash", candidate_top_k=1)
    rows = search(db, "common common rare", idx)
    assert [
        (r["chunk_id"], r["dense_rank"], r["bm25_rank"], r["hybrid_rank"], r["rrf_score"])
        for r in rows
    ] == [("c0-0", 1, None, 1, 1 / 61), ("c1-0", None, 1, 2, 1 / 61)]
    # The unfiltered dense winner is a polymer; filtering after truncation loses c2-0.
    assert (
        search(db, "common common rare", idx, mode="dense", material_class="metal")[0]["chunk_id"]
        == "c2-0"
    )


def questions():
    return {
        "eval_set_version": "v1",
        "questions": [
            {
                "question_id": "q",
                "query": "load ASTM D3039/D3039M PEEK-CF20 10.1234/cf",
                "gold_source_ids": [f"s{i}" for i in range(6)],
            },
            {
                "question_id": "q2",
                "query": "steel",
                "gold_source_ids": ["s0"],
                "material_class": "metal",
            },
        ],
    }


def test_eval(corpus, tmp_path, monkeypatch):
    db, idx = corpus
    build_index(db, idx, dense_backend="local_hash")
    report = run_eval(db, questions(), idx)
    assert show_eval_run(db) == report
    q = report["per_question"][0]
    assert q["gold_exceeds_top_k"] and q["theoretical_max_recall"] == 5 / 6
    for mode in ("bm25", "dense", "hybrid"):
        assert q[mode]["retrieved_source_ids"] == ["s0", "s1", "s2", "s3", "s4"]
        assert report[mode + "_recall_at_k"] == (5 / 6) / 2
        assert (q[mode]["numerator"], q[mode]["denominator"]) == (5, 6)
    out = tmp_path / "docs/results/run.json"
    export_eval_report(report, out, project_root=tmp_path)
    assert json.loads(out.read_text())["per_question"][0]["theoretical_max_recall"] == 5 / 6
    # Overwriting an existing report without explicit overwrite=True must fail closed.
    with pytest.raises(FileExistsError):
        export_eval_report(report, out, project_root=tmp_path)
    # Reject a malformed stored metric instead of publishing arbitrary prose.
    unsafe = {**report, "hybrid_recall_at_k": "/home/private/file"}
    with pytest.raises(ValueError):
        export_eval_report(unsafe, out, project_root=tmp_path, overwrite=True)
    assert "private" not in out.read_text()
    # Exporting to the same file as --eval-set (including hardlink/case alias) must fail closed.
    eval_file = tmp_path / "var/reports/eval_in.json"
    eval_file.parent.mkdir(parents=True, exist_ok=True)
    eval_file.write_text(json.dumps(questions()), encoding="utf-8")
    with pytest.raises(ValueError, match="overwrite input"):
        run_eval(db, eval_file, idx, export=eval_file, overwrite=True, project_root=tmp_path)
    alias_file = tmp_path / "var/reports/eval_in_alias.json"
    alias_file.hardlink_to(eval_file)
    with pytest.raises(ValueError, match="overwrite input"):
        run_eval(db, eval_file, idx, export=alias_file, overwrite=True, project_root=tmp_path)
    dir_target = tmp_path / "var/reports/dir_target.json"
    dir_target.mkdir()
    with pytest.raises(IsADirectoryError):
        export_eval_report(report, dir_target, project_root=tmp_path)
    assert "questions" in json.loads(eval_file.read_text())
    md = tmp_path / "var/reports/summary.md"
    export_eval_report(report, md, project_root=tmp_path)
    assert "5/6" in md.read_text() and "theoretical_max_recall" in md.read_text()
    assert "ASTM" not in out.read_text() and "ASTM" not in md.read_text()
    # Strict ledger audit intentionally forbids the preview/rejected fixture rows.
    clean = tmp_path / "audit.db"
    init_database(clean)
    assert run_audit(clean, results_dir=md.parent).passed
    monkeypatch.setattr("tensile_kb.audit.find_project_root", lambda: tmp_path)
    runner = CliRunner()
    audit = runner.invoke(app, ["audit", "--strict", "--db", str(clean)])
    assert audit.exit_code == 0, audit.output
    show = runner.invoke(
        app, ["eval", "show", "--db", str(db), "--run-id", report["run_id"], "--json"]
    )
    assert show.exit_code == 0 and json.loads(show.output) == report
    data = questions()
    for invalid in [[], ["s0", "s0"], [" "]]:
        data["questions"][0]["gold_source_ids"] = invalid
        with pytest.raises(ValueError):
            EvalSetContract.model_validate(data)
    duplicate = questions()
    duplicate["questions"].append(duplicate["questions"][0])
    with pytest.raises(ValueError, match="duplicate question ID"):
        EvalSetContract.model_validate(duplicate)
    data["questions"][0]["gold_source_ids"] = ["missing"]
    with pytest.raises(ValueError, match="missing"):
        run_eval(db, data, idx)
    m = build_index(db, idx, include_draft=True, dense_backend="local_hash")
    assert m["warning"] and "s6" in m["source_ids"] and "s7" not in m["source_ids"]
    with pytest.raises(ValueError, match="formal"):
        run_eval(db, questions(), idx)


def test_cli_lifecycle(corpus, tmp_path):
    db, idx = corpus
    runner = CliRunner()

    def invoke(*args):
        result = runner.invoke(app, [*args, "--db", str(db), "--index-dir", str(idx), "--json"])
        assert result.exit_code == 0, result.output
        return json.loads(result.output)

    builds = [invoke("index", "build", "--dense-backend", "local_hash") for _ in range(2)]
    assert builds[0]["generation_id"] != builds[1]["generation_id"]
    assert builds[0]["corpus_sha256"] == builds[1]["corpus_sha256"]
    assert invoke("index", "status") == {**builds[1], "is_stale": False}
    assert invoke("search", "steel", "--mode", "bm25")[0]["doi"] == "10.1234/1"
    spec = tmp_path / "eval.yaml"
    spec.write_text(json.dumps(questions()))
    report = invoke("eval", "run", "--eval-set", str(spec))
    assert report["generation_id"] == builds[1]["generation_id"]


def test_fail_closed_generation_and_tokenizer(corpus, monkeypatch, tmp_path):
    db, idx = corpus
    with pytest.raises(LookupError, match="no active index generation"):
        get_index_status(db, tmp_path / "missing_idx")
    m = build_index(db, idx, dense_backend="local_hash")
    manifest = idx / m["generation_id"] / "manifest.json"
    manifest.write_text(json.dumps({**m, "tokenizer_backend": "jieba"}))
    monkeypatch.setitem(sys.modules, "jieba", None)
    with pytest.raises(ImportError):
        search(db, "query", idx)
    (idx / "current.json").write_text(json.dumps({"generation_id": "../outside"}))
    with pytest.raises(ValueError, match="generation"):
        get_index_status(db, idx)

    # Punctuation-only corpus (avgdl == 0) must not raise ZeroDivisionError during BM25 search.
    punc_db, punc_idx = tmp_path / "punc.db", tmp_path / "punc_idx"
    init_database(punc_db)
    with sqlite_session(punc_db) as conn:
        conn.execute(
            "INSERT INTO knowledge_sources(source_id,source_kind,title,doi,review_status,reviewer,reviewed_at) "
            "VALUES ('p0','oa_paper','paper','10.1/p0','human_approved','r','2026-01-01')"
        )
        conn.execute(
            "INSERT INTO retrieval_chunks(chunk_id,source_id,chunk_index,origin_type,content,content_sha256,chunker_version) "
            "VALUES ('pc0','p0',0,'manual_summary','---',?,'1')",
            (hashlib.sha256(b"---").hexdigest(),),
        )
    build_index(punc_db, punc_idx, dense_backend="local_hash")
    assert search(punc_db, "steel", punc_idx, mode="bm25") == []


def test_eval_expands_past_long_single_source_chunks(tmp_path):
    """A single long paper with 31 matching chunks must not starve Top-5 unique sources."""
    db, idx = tmp_path / "long.db", tmp_path / "long_idx"
    init_database(db)
    with sqlite_session(db) as conn:
        for i in range(5):
            conn.execute(
                "INSERT INTO knowledge_sources(source_id,source_kind,title,doi,review_status,reviewer,reviewed_at) "
                "VALUES (?,'oa_paper','paper',?,'human_approved','r','2026-01-01')",
                (f"s{i}", f"10.2000/{i}"),
            )
            content = "tensile peek modulus" if i == 0 else "tensile peek"
            for j in range(31 if i == 0 else 1):
                conn.execute(
                    "INSERT INTO retrieval_chunks(chunk_id,source_id,chunk_index,origin_type,content,content_sha256,chunker_version) "
                    "VALUES (?,?,?,'manual_summary',?,?,'1')",
                    (f"c{i}-{j:02d}", f"s{i}", j, content, hashlib.sha256(content.encode()).hexdigest()),
                )
    build_index(db, idx, dense_backend="local_hash", candidate_top_k=30)
    spec = {
        "eval_set_version": "long-v1",
        "questions": [
            {
                "question_id": "long-q1",
                "query": "tensile peek modulus",
                "gold_source_ids": [f"s{i}" for i in range(5)],
            }
        ],
    }
    report = run_eval(db, spec, idx, top_k=5)
    for mode in ("dense", "bm25", "hybrid"):
        assert report[mode + "_recall_at_k"] == 1.0
        assert set(report["per_question"][0][mode]["retrieved_source_ids"]) == {f"s{i}" for i in range(5)}


def test_doi_url_cross_match_and_search_provenance_scope(tmp_path):
    db, idx = tmp_path / "doi.db", tmp_path / "doi_idx"
    init_database(db)
    with sqlite_session(db) as conn:
        conn.execute(
            "INSERT INTO knowledge_sources(source_id,source_kind,title,doi,review_status,reviewer,reviewed_at) "
            "VALUES ('d1','oa_paper','PEEK study','10.1016/j.addma.2024.104001','human_approved','r','2026-01-01')"
        )
        text = "Reference: https://doi.org/10.1016/j.addma.2024.104001?utm_source=test#sec1"
        conn.execute(
            "INSERT INTO retrieval_chunks(chunk_id,source_id,chunk_index,origin_type,content,content_sha256,chunker_version) "
            "VALUES ('dc1','d1',0,'manual_summary',?,?,'1')",
            (text, hashlib.sha256(text.encode()).hexdigest()),
        )
    build_index(db, idx, dense_backend="local_hash")
    hits = search(db, "10.1016/j.addma.2024.104001", idx, mode="bm25")
    assert len(hits) == 1
    assert hits[0]["chunk_id"] == "dc1"
    assert hits[0]["review_status"] == "human_approved"
    assert hits[0]["corpus_scope"] == "formal"
    # Building an index whose directory contains the database (e.g. --db var/indexes/current.json)
    # must fail closed without touching the database.
    bad_idx = tmp_path / "var/indexes"
    bad_idx.mkdir(parents=True, exist_ok=True)
    bad_db = bad_idx / "current.json"
    bad_db.write_bytes(db.read_bytes())
    with pytest.raises(ValueError, match="index_dir"):
        build_index(bad_db, bad_idx, dense_backend="local_hash", project_root=tmp_path)
    with sqlite_session(bad_db, readonly=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM retrieval_chunks").fetchone()[0] == 1


@pytest.mark.rag
def test_chroma(corpus):
    chromadb = pytest.importorskip("chromadb")
    db, idx = corpus

    def embed(texts):
        return [[1.0, float("steel" in t)] for t in texts]

    m = build_index(db, idx, dense_backend="chroma_bge_m3", embedder=embed)
    coll = chromadb.PersistentClient(
        path=str(Path(idx) / m["generation_id"] / "chroma"),
        settings=chromadb.config.Settings(anonymized_telemetry=False),
    ).get_collection("chunks")
    assert not any(coll.get()["documents"] or [])
    row = search(db, "steel", idx, mode="dense", embedder=embed)[0]
    assert row["content"] == "load steel" and row["chunk_id"] == "c1-0"
    build_index(db, idx, dense_backend="local_hash")
    reference = search(db, "steel", idx, mode="dense")[0]
    fields = [
        "chunk_id",
        "source_id",
        "source_kind",
        "title",
        "doi",
        "page_no",
        "section_path",
        "material_class",
        "origin_type",
        "fulltext_allowed",
        "content",
    ]
    assert [row[k] for k in fields] == [reference[k] for k in fields]
