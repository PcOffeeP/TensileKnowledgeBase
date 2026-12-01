"""Rebuild one managed Neo4j namespace from a single approved SQLite read."""

import json
import os
from contextlib import nullcontext

from tensile_kb.db.connection import sqlite_session
from tensile_kb.kg.store import fetch_approved_kg_snapshot

# group, label, SQLite identifier, constraint name
_NODES = (
    ("entities", "Entity", "entity_id", "tkb_entity_uid"),
    ("sources", "Source", "source_id", "tkb_source_uid"),
    ("experiment_records", "ExperimentRecord", "record_id", "tkb_experiment_record_uid"),
    ("assertions", "Assertion", "assertion_id", "tkb_assertion_uid"),
)
_EDGES = (
    ("SUBJECT", "Entity", "subject_id"),
    ("OBJECT", "Entity", "object_id"),
    ("SUPPORTED_BY", "Source", "source_id"),
    ("OBSERVED_IN", "ExperimentRecord", "experiment_record_id"),
)


def _project(tx, snapshot, namespace):
    expected = {}
    for group, label, key, _ in _NODES:
        rows = []
        for item in snapshot[group]:
            props = {
                k: json.dumps(v, ensure_ascii=False, sort_keys=True) if isinstance(v, dict) else v
                for k, v in item.items()
            }
            rows.append(dict(props, uid=f"{namespace}:{item[key]}", tkb_namespace=namespace))
        expected[group] = [row["uid"] for row in rows]
        tx.run(
            f"UNWIND $rows AS row MERGE (n:TKB{label} {{uid: row.uid}}) SET n = row, n:{label}",
            rows=rows,
        ).consume()
    for rel, label, key in _EDGES:
        # A null target (evidence kind changed) also retires the old edge.
        rows = [
            {
                "uid": f"{namespace}:{a['assertion_id']}",
                "target": f"{namespace}:{a[key]}" if a[key] else None,
            }
            for a in snapshot["assertions"]
        ]
        tx.run(
            f"""UNWIND $rows AS row MATCH (a:TKBAssertion {{uid:row.uid}})-[r:{rel}]->(old)
            WHERE row.target IS NULL OR old.uid <> row.target DELETE r""",
            rows=rows,
        ).consume()
        tx.run(
            f"""UNWIND $rows AS row MATCH (a:TKBAssertion {{uid:row.uid}}), (n:TKB{label} {{uid:row.target}})
            MERGE (a)-[:{rel}]->(n)""",
            rows=rows,
        ).consume()
    pruned = {}
    for group, label, _, _ in reversed(_NODES):
        summary = tx.run(
            f"""MATCH (n:TKB{label} {{tkb_namespace:$namespace}})
            WHERE NOT n.uid IN $uids DETACH DELETE n""",
            namespace=namespace,
            uids=expected[group],
        ).consume()
        pruned[group] = summary.counters.nodes_deleted
    return pruned


def sync_neo4j(
    db_path,
    *,
    uri=None,
    user=None,
    password=None,
    database="neo4j",
    namespace="tensile_kb",
    dry_run=False,
    driver=None,
) -> dict:
    if not namespace.strip() or ":" in namespace:
        raise ValueError("namespace must be nonempty and cannot contain the uid delimiter (:)")
    if not database.strip():
        raise ValueError("database must be nonempty")
    with sqlite_session(db_path, readonly=True) as conn:
        snapshot = fetch_approved_kg_snapshot(conn)
    counts = {k: len(v) for k, v in snapshot.items()}
    result = {
        "backend": "neo4j",
        "dry_run": dry_run,
        "namespace": namespace,
        "expected_counts": counts,
        "synced_counts": dict.fromkeys(counts, 0),
        "pruned_counts": dict.fromkeys(counts, 0),
    }
    if dry_run:
        return result
    try:
        if driver is None:
            try:
                from neo4j import GraphDatabase
            except ImportError as exc:
                raise ImportError(
                    "neo4j driver is not installed; install optional group via `uv sync --extra kg`"
                ) from exc

            manager = GraphDatabase.driver(
                os.getenv("NEO4J_URI", "bolt://127.0.0.1:7687") if uri is None else uri,
                auth=(
                    os.getenv("NEO4J_USER", "neo4j") if user is None else user,
                    os.getenv("NEO4J_PASSWORD", "tensile_kb_local")
                    if password is None
                    else password,
                ),
            )
        else:
            manager = nullcontext(driver)
        with manager as client, client.session(database=database) as session:
            for _, label, _, constraint in _NODES:
                session.run(
                    f"CREATE CONSTRAINT {constraint} IF NOT EXISTS FOR (n:TKB{label}) REQUIRE n.uid IS UNIQUE"
                ).consume()
            result["pruned_counts"] = session.execute_write(_project, snapshot, namespace)
    except ImportError:
        raise
    except Exception as exc:
        raise RuntimeError(f"Neo4j sync failed: {exc}") from exc
    result["synced_counts"] = counts.copy()
    return result
