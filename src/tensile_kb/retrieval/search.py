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
    "review_status",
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

    def _score_bm25(self, query, ids):
        store = self.store
        docs = store["docs"]
        bm25 = {}
        terms = tokenize(query, self.manifest["tokenizer_backend"])
        avgdl = store["avgdl"]
        for i in ids:
            d = docs[i]
            total = 0.0
            for t in terms:
                if tf := d["tf"].get(t):
                    df = store["df"][t]
                    idf = math.log1p((len(docs) - df + 0.5) / (df + 0.5))
                    norm = 1 - store["b"] + (store["b"] * d["length"] / avgdl if avgdl > 0 else 0.0)
                    total += idf * tf * (store["k1"] + 1) / (tf + store["k1"] * norm)
            if total > 0:
                bm25[i] = total
        return bm25

    def _score_dense(self, query, ids, filters):
        if not ids:
            return {}
        if self.score_dense is None:
            self.score_dense = scorer(self.directory, self.manifest, self.embedder)
        return self.score_dense(query, ids, filters)

    def ranked(
        self,
        query,
        filters,
        limit,
        *,
        mode="hybrid",
        min_unique_sources=None,
        allowed_source_ids: set[str] | frozenset[str] | None = None,
    ):
        if limit < 1:
            raise ValueError("candidate_top_k must be positive")
        docs = self.store["docs"]
        ids = [
            i
            for i, d in docs.items()
            if all(d["metadata"][k] == v for k, v in filters.items())
            and (allowed_source_ids is None or d["metadata"]["source_id"] in allowed_source_ids)
        ]
        want_dense = mode in {"dense", "hybrid", "all"}
        want_bm25 = mode in {"bm25", "hybrid", "all"}
        dense_filters = dict(filters)
        if allowed_source_ids and "source_id" not in dense_filters:
            dense_filters["source_id"] = {"$in": sorted(allowed_source_ids)}
        dense = self._score_dense(query, ids, dense_filters) if want_dense else {}
        bm25 = self._score_bm25(query, ids) if want_bm25 else {}

        if mode == "bm25":
            br = ranks(bm25, None if min_unique_sources else limit)
            return {
                "bm25": [
                    {
                        "chunk_id": i,
                        "source_id": self.sources[i],
                        "dense_rank": None,
                        "bm25_rank": br[i],
                        "hybrid_rank": None,
                        "rrf_score": None,
                        "dense_score": None,
                        "bm25_score": bm25[i],
                    }
                    for i in br
                ]
            }
        if mode == "dense":
            dr = ranks(dense, None if min_unique_sources else limit)
            return {
                "dense": [
                    {
                        "chunk_id": i,
                        "source_id": self.sources[i],
                        "dense_rank": dr[i],
                        "bm25_rank": None,
                        "hybrid_rank": None,
                        "rrf_score": None,
                        "dense_score": dense[i],
                        "bm25_score": None,
                    }
                    for i in dr
                ]
            }

        # Hybrid / all modes: expand hybrid candidate pool if needed so source-level evaluation
        # never truncates unique sources when a single long document contributes many top chunks.
        k = self.manifest["rrf_k"]
        max_pool = max(len(dense), len(bm25), 1)
        pool = limit
        while True:
            dr_pool = ranks(dense, pool)
            br_pool = ranks(bm25, pool)
            fusion = {
                i: sum(1 / (k + r[i]) for r in (dr_pool, br_pool) if i in r)
                for i in dr_pool.keys() | br_pool.keys()
            }
            hr = ranks(fusion)
            if (
                min_unique_sources is None
                or len({self.sources[i] for i in hr}) >= min_unique_sources
                or pool >= max_pool
            ):
                break
            pool = min(pool * 2, max_pool)

        dr_out = ranks(dense) if min_unique_sources is not None else dr_pool
        br_out = ranks(bm25) if min_unique_sources is not None else br_pool

        def _entry(i):
            return {
                "chunk_id": i,
                "source_id": self.sources[i],
                "dense_rank": dr_out.get(i),
                "bm25_rank": br_out.get(i),
                "hybrid_rank": hr.get(i),
                "rrf_score": fusion.get(i),
                "dense_score": dense[i] if i in dr_out else None,
                "bm25_score": bm25[i] if i in br_out else None,
            }

        return {
            "dense": [_entry(i) for i in dr_out],
            "bm25": [_entry(i) for i in br_out],
            "hybrid": [_entry(i) for i in hr],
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
            mode=mode,
        )
        selected = ranked[mode][:top_k]
        return hydrate_hits(conn, selected, engine.manifest["corpus_scope"])


def hydrate_hits(conn, selected, scope):
    for hit in selected:
        row = conn.execute(
            """SELECT c.*, s.source_kind, s.title, s.standard_code,
                             s.standard_version, s.doi, s.year, s.review_status FROM retrieval_chunks c
                             JOIN knowledge_sources s USING(source_id) WHERE chunk_id=?""",
            (hit["chunk_id"],),
        ).fetchone()
        hit.update({k: row[k] for k in FIELDS})
        hit["corpus_scope"] = scope
    return selected
