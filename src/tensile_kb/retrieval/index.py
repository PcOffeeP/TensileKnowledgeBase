"""Immutable retrieval generations with a single atomic publication point."""

import hashlib
import json
import os
import re
import shutil
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from tensile_kb.config import assert_writable_artifact_path, find_project_root
from tensile_kb.db.connection import sqlite_session
from tensile_kb.knowledge.sources import fetch_formal_retrieval_chunks, fetch_retrieval_chunks

from .dense import write_dense
from .tokenizer import tokenize, tokenizer_version

META = ("source_id", "source_kind", "origin_type", "material_class")
HASH_FIELDS = (
    "chunk_id",
    "content_sha256",
    "source_id",
    "source_kind",
    "origin_type",
    "material_class",
    "chunker_version",
)
STALE = "active index generation is stale; run tkb index build"


def location(index_dir, project_root):
    root = project_root or find_project_root()
    return assert_writable_artifact_path(
        Path(index_dir or root / "var/indexes"), kind="index", project_root=root
    )


def corpus(conn, scope, *, metadata_only=False):
    if scope == "formal":
        return fetch_formal_retrieval_chunks(conn, metadata_only=metadata_only)
    if scope == "draft_preview":
        return fetch_retrieval_chunks(conn, include_draft=True, metadata_only=metadata_only)
    raise ValueError("unknown corpus scope")


def fingerprint(rows):
    tuples = sorted(
        (
            *(r[k] for k in HASH_FIELDS),
            hashlib.sha256(r["content"].encode("utf-8")).hexdigest(),
        )
        for r in rows
    )
    return hashlib.sha256(json.dumps(tuples, separators=(",", ":")).encode()).hexdigest()


def atomic_json(path, data):
    tmp = None
    try:
        with NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False) as stream:
            tmp = Path(stream.name)
            json.dump(data, stream, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def active(index_dir=None, project_root=None):
    base = location(index_dir, project_root)
    pointer = base / "current.json"
    if not pointer.is_file():
        raise LookupError("no active index generation; run tkb index build")
    gid = json.loads(pointer.read_text())["generation_id"]
    if (
        not isinstance(gid, str)
        or not re.fullmatch("[a-f0-9]{32}", gid)
        or (base / gid).is_symlink()
    ):
        raise ValueError("invalid generation_id")
    directory = base / gid
    manifest = json.loads((directory / "manifest.json").read_text())
    if manifest["generation_id"] != gid:
        raise ValueError("generation mismatch")
    return directory, manifest


def build_index(
    db_path,
    index_dir=None,
    *,
    include_draft=False,
    dense_backend="chroma_bge_m3",
    tokenizer_backend="builtin",
    embedding_model="BAAI/bge-m3",
    embedding_revision=None,
    embedder=None,
    rrf_k=60,
    candidate_top_k=30,
    project_root=None,
):
    if min(rrf_k, candidate_top_k) < 1:
        raise ValueError("ranking parameters must be positive")
    base = location(index_dir, project_root)
    db_resolved = Path(db_path).expanduser().resolve()
    if db_resolved.is_relative_to(base):
        raise ValueError("database path cannot reside inside index_dir")
    pointer = base / "current.json"
    if pointer.exists():
        if pointer.is_dir():
            raise IsADirectoryError(f"index pointer is a directory: {pointer}")
        if db_resolved.exists() and pointer.samefile(db_resolved):
            raise ValueError("index pointer cannot overwrite database")
        try:
            existing_ptr = json.loads(pointer.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError("existing current.json is not a valid index pointer") from exc
        if not isinstance(existing_ptr, dict) or not isinstance(
            existing_ptr.get("generation_id"), str
        ):
            raise ValueError("existing current.json is not a valid index pointer")
    scope = "draft_preview" if include_draft else "formal"
    with sqlite_session(db_path, readonly=True) as conn:
        rows = corpus(conn, scope)
    if not rows:
        raise ValueError("empty retrieval corpus")
    sources = sorted({r["source_id"] for r in rows})
    gid = uuid4().hex
    manifest = {
        "generation_id": gid,
        "created_at": datetime.now(UTC).isoformat(),
        "corpus_scope": scope,
        "corpus_sha256": fingerprint(rows),
        "chunk_count": len(rows),
        "source_count": len(sources),
        "source_ids": sources,
        "chunker_versions": sorted({r["chunker_version"] for r in rows}),
        "dense_backend": dense_backend,
        "embedding_model": embedding_model if dense_backend != "local_hash" else "local_hash_v1",
        "embedding_revision": embedding_revision,
        "tokenizer_backend": tokenizer_backend,
        "tokenizer_version": tokenizer_version(tokenizer_backend),
        "rrf_k": rrf_k,
        "candidate_top_k": candidate_top_k,
    }
    directory = base / gid
    directory.mkdir(parents=True)
    try:
        docs = {}
        df = Counter()
        for r in rows:
            terms = tokenize(r["content"], tokenizer_backend)
            tf = Counter(terms)
            df.update(tf.keys())
            docs[r["chunk_id"]] = {
                "tf": tf,
                "length": len(terms),
                "metadata": {k: r[k] for k in META},
            }
        store = {
            "docs": docs,
            "df": df,
            "avgdl": sum(d["length"] for d in docs.values()) / len(docs),
            "k1": 1.5,
            "b": 0.75,
        }
        bm25 = directory / "bm25.json"
        bm25.write_text(json.dumps(store))
        write_dense(directory, manifest, rows, docs, embedder)
        file = directory / "manifest.json"
        atomic_json(file, manifest)
        if json.loads(file.read_text()) != manifest or json.loads(bm25.read_text()) != store:
            raise ValueError("generation verification failed")
        atomic_json(base / "current.json", {"generation_id": gid})
    except BaseException:
        shutil.rmtree(directory, ignore_errors=True)
        raise
    return {
        **manifest,
        **(
            {"warning": "Draft preview includes unverified sources; not for evaluation."}
            if include_draft
            else {}
        ),
    }


def get_index_status(db_path, index_dir=None, *, project_root=None):
    _, m = active(index_dir, project_root)
    with sqlite_session(db_path, readonly=True) as conn:
        rows = corpus(conn, m["corpus_scope"], metadata_only=True)
        return {**m, "is_stale": fingerprint(rows) != m["corpus_sha256"]}
