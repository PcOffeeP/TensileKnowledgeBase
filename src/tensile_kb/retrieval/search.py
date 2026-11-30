"""Rank both paths against one pinned generation and one SQLite corpus snapshot."""

import json
import math

from tensile_kb.db.connection import sqlite_session

from .dense import scorer
from .index import STALE, active, corpus, fingerprint
from .tokenizer import tokenize, tokenizer_version

MODES = ("dense", "bm25", "hybrid")
FIELDS = [
    "chunk_id",
    "source_id",
    "source_kind",
    "title",
    "standard_code",
    "standard_version",
    "doi",
    "year",
    "page_no",
    "section_path",
    "origin_type",
    "material_class",
    "fulltext_allowed",
    "content",
]


def ranks(scores, limit=None):
    ordered = sorted(scores, key=lambda i: (-round(scores[i], 12), i))[:limit]
    return {i: n for n, i in enumerate(ordered, 1)}


class Retriever:
    def __init__(self, conn, index_dir, project_root, embedder, formal_only=False):
        directory, self.manifest = active(index_dir, project_root)
        m = self.manifest
        if formal_only and m["corpus_scope"] != "formal":
            raise ValueError("evaluation requires a formal generation")
        rows = corpus(conn, m["corpus_scope"], metadata_only=True)
        if fingerprint(rows) != m["corpus_sha256"]:
            raise ValueError(STALE)
        if tokenizer_version(m["tokenizer_backend"]) != m["tokenizer_version"]:
            raise ValueError("tokenizer version mismatch")
        self.sources = {r["chunk_id"]: r["source_id"] for r in rows}
        self.store = json.loads((directory / "bm25.json").read_text())
        self.directory = directory
        self.embedder = embedder
        self.score_dense = None

    def ranked(self, query, filters, limit):
        if limit < 1:
            raise ValueError("candidate_top_k must be positive")
        store = self.store
        docs = store["docs"]
        ids = [i for i, d in docs.items() if all(d["metadata"][k] == v for k, v in filters.items())]
        if ids and self.score_dense is None:
            self.score_dense = scorer(self.directory, self.manifest, self.embedder)
        dense = self.score_dense(query, ids, filters) if ids else {}
        bm25 = {}
        terms = tokenize(query, self.manifest["tokenizer_backend"])
        for i in ids:
            d = docs[i]
            total = 0.0
            for t in terms:
                if tf := d["tf"].get(t):
                    df = store["df"][t]
                    idf = math.log1p((len(docs) - df + 0.5) / (df + 0.5))
                    avgdl = store["avgdl"]
                    norm = 1 - store["b"] + (store["b"] * d["length"] / avgdl if avgdl > 0 else 0.0)
                    total += idf * tf * (store["k1"] + 1) / (tf + store["k1"] * norm)
            if total > 0:
                bm25[i] = total
        dr, br = ranks(dense, limit), ranks(bm25, limit)
        k = self.manifest["rrf_k"]
        fusion = {i: sum(1 / (k + r[i]) for r in (dr, br) if i in r) for i in dr.keys() | br.keys()}
        hr = ranks(fusion)
        results = {
            i: {
                "chunk_id": i,
                "source_id": self.sources[i],
                "dense_rank": dr.get(i),
                "bm25_rank": br.get(i),
                "hybrid_rank": hr[i],
                "rrf_score": fusion[i],
                "dense_score": dense[i] if i in dr else None,
                "bm25_score": bm25[i] if i in br else None,
            }
            for i in hr
        }
        return {
            mode: [results[i] for i in rank] for mode, rank in zip(MODES, (dr, br, hr), strict=True)
        }


def search(
    db_path,
    query,
    index_dir=None,
    *,
    mode="hybrid",
    top_k=5,
    candidate_top_k=None,
    material_class=None,
    source_kind=None,
    origin_type=None,
    project_root=None,
    embedder=None,
):
    if mode not in MODES or top_k < 1:
        raise ValueError("invalid search mode or top_k")
    filters = {
        "material_class": material_class,
        "source_kind": source_kind,
        "origin_type": origin_type,
    }
    with sqlite_session(db_path, readonly=True) as conn:
        conn.execute("BEGIN")  # Hash and hydrate within the same read snapshot.
        engine = Retriever(conn, index_dir, project_root, embedder)
        ranked = engine.ranked(
            query,
            {k: v for k, v in filters.items() if v is not None},
            engine.manifest["candidate_top_k"] if candidate_top_k is None else candidate_top_k,
        )
        selected = ranked[mode][:top_k]
        for hit in selected:
            row = conn.execute(
                """SELECT c.*, s.source_kind, s.title, s.standard_code,
                                 s.standard_version, s.doi, s.year FROM retrieval_chunks c
                                 JOIN knowledge_sources s USING(source_id) WHERE chunk_id=?""",
                (hit["chunk_id"],),
            ).fetchone()
            hit.update({k: row[k] for k in FIELDS})
        return selected
