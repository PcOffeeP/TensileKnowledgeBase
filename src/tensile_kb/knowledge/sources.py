"""Reconcile one complete standards or OA manifest snapshot, never the other kind."""

import hashlib
from pathlib import Path

import yaml

from tensile_kb.config import find_project_root, load_external_sources, load_extra_oa_paper_dirs
from tensile_kb.db.connection import init_database, sqlite_session
from tensile_kb.domain.models import (
    ContractBase,
    KnowledgeSourceContract,
    OAPaperManifestContract,
    StandardSeedEntryContract,
)
from tensile_kb.ingest.dataset_batch import upsert
from tensile_kb.knowledge import chunking


class StandardsSnapshot(ContractBase):
    standards: list[StandardSeedEntryContract]


def _standard(entry, eligible, protected):
    if protected and (
        protected["standard_code"] != entry.standard_code
        or protected["standard_version"] != entry.standard_version
    ):
        raise ValueError(f"cannot mutate KG standard identity: {entry.source_id}")
    source = KnowledgeSourceContract(
        **entry.model_dump(exclude={"scope_summary", "validity_notes", "material_class"}),
        source_kind="standard_summary",
        fulltext_allowed=False,
        local_rel_path=None,
        file_sha256=None,
    )
    prefix = (
        f"[{entry.standard_code} {entry.standard_version} | {entry.title} | {entry.material_class}]"
    )
    chunks = (
        [
            chunking.make_chunk(
                entry.source_id,
                chunking.STANDARD_VERSION,
                i,
                f"{prefix}\n{getattr(entry, key)}",
                "manual_summary",
                key,
                None,
                entry.material_class,
                False,
            )
            for i, key in enumerate(("scope_summary", "validity_notes"))
        ]
        if eligible
        else []
    )
    return source, chunks


def _paper(entry, eligible, protected, roots):
    data = None
    digest = None
    if entry.fulltext_allowed:
        matches = []
        seen = set()
        for root in roots:
            file = (root / entry.local_rel_path).resolve()
            if not file.is_relative_to(root):
                raise ValueError("local_rel_path escapes search root")
            if file.is_file() and file not in seen:
                seen.add(file)
                matches.append(file)
        if len(matches) > 1:
            raise ValueError(f"ambiguous local_rel_path: {entry.local_rel_path}")
        if not matches:
            raise ValueError(f"local_rel_path not found: {entry.local_rel_path}")
        with matches[0].open("rb") as stream:
            if eligible:
                data = stream.read()  # hash and parse the exact same bytes
                digest = hashlib.sha256(data).hexdigest()
            else:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if entry.expected_sha256 and digest != entry.expected_sha256:
            raise ValueError("expected_sha256 mismatch")
    if protected and (
        protected["file_sha256"] != digest
        or protected["doi"] != entry.doi
        or (protected["fulltext_allowed"] and not entry.fulltext_allowed)
    ):
        raise ValueError(f"cannot mutate KG source provenance or license: {entry.source_id}")
    source = KnowledgeSourceContract(
        **entry.model_dump(exclude={"expected_sha256", "material_class", "manual_summary"}),
        file_sha256=digest,
        source_kind="oa_paper",
    )
    chunks = []
    if data is not None:
        chunks = chunking.chunk_document(
            entry.source_id, chunking.extract_pdf_pages_pymupdf(data), entry.material_class
        )
    elif eligible and not entry.fulltext_allowed and entry.manual_summary:
        chunks = [
            chunking.make_chunk(
                entry.source_id,
                chunking.PDF_VERSION,
                0,
                entry.manual_summary,
                "manual_summary",
                "manual_summary",
                None,
                entry.material_class,
                False,
            )
        ]
    return source, chunks


def fetch_formal_retrieval_chunks(conn, *, metadata_only=False):
    """Canonical formal-corpus query: strictly human_approved sources and copyright-compliant chunks."""
    return fetch_retrieval_chunks(conn, include_draft=False, metadata_only=metadata_only)


def fetch_retrieval_chunks(conn, *, include_draft, metadata_only=False):
    columns = (
        "c.chunk_id, c.content, c.content_sha256, c.source_id, s.source_kind, c.origin_type, c.material_class, c.chunker_version"
        if metadata_only
        else "c.*, s.source_kind, s.title, s.standard_code, s.standard_version, s.doi, s.year"
    )
    return conn.execute(
        f"""
        SELECT {columns}
        FROM retrieval_chunks c
        JOIN knowledge_sources s ON s.source_id = c.source_id
        WHERE (s.review_status = 'human_approved' OR (? AND s.review_status = 'draft_unverified'))
          AND NOT (s.source_kind = 'standard_summary' AND (s.fulltext_allowed != 0 OR c.origin_type != 'manual_summary'))
          AND NOT (s.fulltext_allowed = 0 AND c.origin_type != 'manual_summary')
        ORDER BY c.source_id, c.chunk_index
        """,
        (include_draft,),
    ).fetchall()


def _reconcile(db, entries, kind, version, prepare, include_draft):
    ids = {e.source_id for e in entries}
    if len(ids) != len(entries):
        raise ValueError("duplicate source_id")
    init_database(db)
    count = 0
    with sqlite_session(db) as conn:
        conn.execute("BEGIN IMMEDIATE")
        existing = {r["source_id"]: r for r in conn.execute("SELECT * FROM knowledge_sources")}
        dois = {r["doi"]: sid for sid, r in existing.items() if r["doi"]}

        def references(sid):
            return {
                r[0]
                for r in conn.execute(
                    "SELECT review_status FROM kg_assertions WHERE source_id=?", (sid,)
                )
            }

        for sid in sorted(existing.keys() - ids):
            if existing[sid]["source_kind"] == kind:
                if references(sid):
                    raise ValueError(f"cannot remove KG source: {sid}")
                conn.execute("DELETE FROM knowledge_sources WHERE source_id=?", (sid,))
                existing.pop(sid)

        for e in entries:
            sid = e.source_id
            old = existing.get(sid)
            if old and old["source_kind"] != kind:
                raise ValueError(f"cross-kind source_id: {sid}")
            if getattr(e, "doi", None) in dois and dois[e.doi] != sid:
                raise ValueError(f"DOI collision: {e.doi}")
            eligible = e.review_status == "human_approved" or (
                include_draft and e.review_status == "draft_unverified"
            )
            refs = references(sid) if old else set()
            if refs and (
                (old["review_status"] == "human_approved" and e.review_status != "human_approved")
                or e.review_status == "rejected"
            ):
                raise ValueError(f"cannot demote KG-referenced source: {sid}")
            source, chunks = prepare(e, eligible, old if refs else None)
            if not eligible or (old and old["fulltext_allowed"] != source.fulltext_allowed):
                conn.execute("DELETE FROM retrieval_chunks WHERE source_id=?", (sid,))
            else:
                conn.execute(
                    "DELETE FROM retrieval_chunks "
                    "WHERE source_id=? AND (chunker_version!=? OR chunk_index>=?)",
                    (sid, version, len(chunks)),
                )
            upsert(conn, "knowledge_sources", ["source_id"], source.model_dump(mode="json"))
            for chunk in chunks:
                upsert(conn, "retrieval_chunks", ["chunk_id"], chunk.model_dump(mode="json"))
            count += len(chunks)
    return {
        "sources": len(entries),
        "chunks": count,
        "warnings": ["Draft chunks enabled; not a formal corpus."] if include_draft else [],
    }


def ingest_standards(db, file=None, include_draft=False):
    file = file or find_project_root() / "data/standards/standards_seed.yaml"
    entries = StandardsSnapshot.model_validate(yaml.safe_load(file.read_text("utf-8"))).standards
    if len({(e.standard_code, e.standard_version) for e in entries}) != len(entries):
        raise ValueError("duplicate standard code/version")
    return _reconcile(
        db, entries, "standard_summary", chunking.STANDARD_VERSION, _standard, include_draft
    )


def ingest_papers(db, manifest, papers_dir=None, extra_dirs=None, include_draft=False):
    root = find_project_root()
    main = papers_dir or load_external_sources(root)["oa_papers_dir"]
    extras = load_extra_oa_paper_dirs(root) if extra_dirs is None else extra_dirs
    roots = {p.resolve() for p in [main, *extras]}
    if any(Path(db).resolve().is_relative_to(p) for p in roots):
        raise ValueError("database inside read-only papers directory")
    entries = OAPaperManifestContract.model_validate(
        yaml.safe_load(manifest.read_text("utf-8"))
    ).papers
    return _reconcile(
        db,
        entries,
        "oa_paper",
        chunking.PDF_VERSION,
        lambda e, ok, protected: _paper(e, ok, protected, roots),
        include_draft,
    )
