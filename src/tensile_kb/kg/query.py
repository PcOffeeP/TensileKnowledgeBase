"""One-hop evidence expansion and retrieval from a pinned, approved corpus."""

import json
import os
from contextlib import nullcontext

from tensile_kb.db.connection import sqlite_session
from tensile_kb.domain.enums import AssertionKind, EntityCategory
from tensile_kb.kg.neo4j_sync import _snapshot_sha256
from tensile_kb.kg.schema import normalized
from tensile_kb.kg.store import _expand_snapshot, fetch_approved_kg_snapshot
from tensile_kb.retrieval.search import MODES, Retriever, hydrate_hits

_ACTIVE = "{tkb_namespace: $namespace, tkb_active: true}"
_MANAGED = "{tkb_managed: true, tkb_namespace: $namespace}"
_GRAPH = f"""MATCH (a:TKBAssertion:Assertion {_ACTIVE})
MATCH (a)-[:SUBJECT {_MANAGED}]->(sub:TKBEntity:Entity {_ACTIVE})
MATCH (a)-[:OBJECT {_MANAGED}]->(obj:TKBEntity:Entity {_ACTIVE})
OPTIONAL MATCH (a)-[:SUPPORTED_BY {_MANAGED}]->(s:TKBSource:Source {_ACTIVE})
OPTIONAL MATCH (a)-[:OBSERVED_IN {_MANAGED}]->(r:TKBExperimentRecord:ExperimentRecord {_ACTIVE})
RETURN properties(a) AS assertion, properties(sub) AS subject, properties(obj) AS object,
       properties(s) AS source, properties(r) AS record"""


def _projected_graph(session, namespace, expected):
    sha = _snapshot_sha256(expected)
    stale = "Neo4j namespace missing or stale; run tkb kg sync-neo4j"
    state = session.run(
        "MATCH (s:TKBSyncState {uid: $state_uid}) RETURN s.snapshot_sha256 AS snapshot_sha256, s.epoch AS epoch",
        state_uid=f"{namespace}:__sync_state__",
    ).single()
    if not state or state["snapshot_sha256"] != sha:
        raise RuntimeError(stale)
    groups = {k: {} for k in expected}
    for row in session.run(_GRAPH, namespace=namespace):
        a = row["assertion"]
        for col, group, pk, fk in [
            ("assertion", "assertions", "assertion_id", "assertion_id"),
            ("subject", "entities", "entity_id", "subject_id"),
            ("object", "entities", "entity_id", "object_id"),
            ("source", "sources", "source_id", "source_id"),
            ("record", "experiment_records", "record_id", "experiment_record_id"),
        ]:
            props = row[col]
            if (props and props[pk]) != a.get(fk):
                raise RuntimeError(stale)
            if props is None:
                continue
            if not expected[group]:
                raise RuntimeError(stale)
            # Neo4j omits null-valued properties; restore the SQLite projection shape.
            item = {key: props.get(key) for key in expected[group][0]}
            for key in ("properties", "qualifiers"):
                if key in item:
                    item[key] = json.loads(item[key])
            groups[group][item[pk]] = item
    graph = {k: [items[i] for i in sorted(items)] for k, items in groups.items()}
    if _snapshot_sha256(graph) != sha:
        raise RuntimeError(stale)
    return graph


def query_kg_and_rag(
    db_path,
    query,
    *,
    backend="sqlite",
    index_dir=None,
    mode="hybrid",
    top_k=5,
    candidate_top_k=None,
    category=None,
    assertion_kind=None,
    direction="both",
    kg_limit=50,
    material_class=None,
    source_kind=None,
    origin_type=None,
    kg_sources_only=False,
    allow_draft_index=False,
    uri=None,
    user=None,
    password=None,
    database="neo4j",
    namespace="tensile_kb",
    project_root=None,
    embedder=None,
    driver=None,
) -> dict:
    term = normalized(query)
    if (
        not term
        or backend not in ("sqlite", "neo4j")
        or mode not in MODES
        or min(top_k, kg_limit) < 1
    ):
        raise ValueError("invalid query, backend, mode or limit")
    if direction not in ("both", "incoming", "outgoing"):
        raise ValueError("invalid direction")
    if category is not None:
        category = EntityCategory(category)
    if assertion_kind is not None:
        assertion_kind = AssertionKind(assertion_kind)
    if backend == "neo4j" and (not namespace.strip() or ":" in namespace or not database.strip()):
        raise ValueError("invalid namespace or database")
    with sqlite_session(db_path, readonly=True) as conn:
        conn.execute("BEGIN")
        snap = fetch_approved_kg_snapshot(conn)
        if backend == "neo4j":
            if driver is None:
                try:
                    from neo4j import GraphDatabase
                except ImportError as exc:
                    raise ImportError(
                        "neo4j driver is not installed; install optional group via `uv sync --extra kg`"
                    ) from exc
            try:
                manager = (
                    nullcontext(driver)
                    if driver is not None
                    else GraphDatabase.driver(
                        os.getenv("NEO4J_URI", "bolt://127.0.0.1:7687") if uri is None else uri,
                        auth=(
                            os.getenv("NEO4J_USER", "neo4j") if user is None else user,
                            os.getenv("NEO4J_PASSWORD", "tensile_kb_local")
                            if password is None
                            else password,
                        ),
                    )
                )
                with manager as client, client.session(database=database) as session:
                    snap = _projected_graph(session, namespace, snap)
            except Exception as exc:
                raise RuntimeError(f"Neo4j query failed: {exc}") from exc
        result = _expand_snapshot(
            snap, query, term, category, assertion_kind, direction, kg_limit, natural=True
        )
        assertions = result["assertions"]
        sources = set(result["clue_source_ids"])
        chunks = {cid for a in assertions for cid in a["evidence_chunk_ids"]}
        terms = sorted(
            t
            for t in {
                *result["clue_standard_codes"],
                *result["clue_dois"],
                *(e["canonical_name"] for e in result["neighbor_entities"]),
            }
            if normalized(t) not in term
        )
        expanded = " ".join([query.strip(), *terms])
        engine = Retriever(
            conn, index_dir, project_root, embedder, formal_only=not allow_draft_index
        )
        manifest = engine.manifest
        filters = {
            "material_class": material_class,
            "source_kind": source_kind,
            "origin_type": origin_type,
        }
        ranked = engine.ranked(
            expanded,
            {k: v for k, v in filters.items() if v is not None},
            manifest["candidate_top_k"] if candidate_top_k is None else candidate_top_k,
            mode=mode,
            allowed_source_ids=sources if kg_sources_only else None,
        )
        scope = manifest["corpus_scope"]
        hits = hydrate_hits(conn, ranked[mode][:top_k], scope)
        for h in hits:
            h.update(
                kg_supported=h["source_id"] in sources,
                matched_via_kg_chunk=h["chunk_id"] in chunks,
                supporting_assertion_ids=[
                    a["assertion_id"] for a in assertions if a["source_id"] == h["source_id"]
                ],
            )
        result.update(
            backend=backend,
            namespace=namespace if backend == "neo4j" else None,
            retrieval_query=expanded,
            mode=mode,
            corpus_scope=scope,
            generation_id=manifest["generation_id"],
            kg_sources_only=kg_sources_only,
            kg_expanded=bool(assertions),
            clue_chunk_ids=sorted(chunks),
            clue_experiment_record_ids=sorted(
                {a["experiment_record_id"] for a in assertions if a["experiment_record_id"]}
            ),
            clue_terms=terms,
            hits=hits,
        )
        if scope != "formal":
            result["warning"] = "Draft preview includes unverified sources."
        return result
