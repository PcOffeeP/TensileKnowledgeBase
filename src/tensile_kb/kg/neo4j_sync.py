"""Rebuild one managed Neo4j namespace from a single approved SQLite read."""

import hashlib
import json
import os
import tempfile
import threading
from contextlib import contextmanager, nullcontext
from pathlib import Path

from tensile_kb.db.connection import sqlite_session
from tensile_kb.kg.store import fetch_approved_kg_snapshot

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None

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
_STATE_CONSTRAINT = (
    "CREATE CONSTRAINT tkb_sync_state_uid IF NOT EXISTS "
    "FOR (n:TKBSyncState) REQUIRE n.uid IS UNIQUE"
)
_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[tuple[str, str, str], threading.Lock] = {}


@contextmanager
def _namespace_sync_lock(target_key: str, database: str, namespace: str):
    """Serialize read-snapshot -> Neo4j-commit per target/database/namespace."""
    key = (target_key, database, namespace)
    with _LOCKS_GUARD:
        lock = _THREAD_LOCKS.setdefault(key, threading.Lock())
    digest = hashlib.sha256(f"{target_key}|{database}|{namespace}".encode()).hexdigest()[:24]
    lock_file = Path(tempfile.gettempdir()) / f"tkb-neo4j-sync-{digest}.lock"
    with lock:
        if fcntl is None:  # pragma: no cover
            yield
            return
        with lock_file.open("a+", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _snapshot_sha256(snapshot: dict) -> str:
    payload = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _read_current_epoch(session, state_uid: str) -> int:
    record = session.run(
        "MATCH (s:TKBSyncState {uid: $state_uid}) RETURN s.epoch AS epoch",
        state_uid=state_uid,
    ).single()
    return 0 if record is None else int(record["epoch"])


def _project(tx, snapshot, namespace, expected_epoch: int, snapshot_sha256: str):
    state_uid = f"{namespace}:__sync_state__"
    # Step 1: Acquire an exclusive write lock on TKBSyncState BEFORE reading s.epoch,
    # preventing READ_COMMITTED concurrent transactions from both passing WHERE s.epoch.
    tx.run(
        """MERGE (s:TKBSyncState {uid: $state_uid})
        ON CREATE SET s.tkb_namespace = $namespace, s.epoch = 0
        SET s._tkb_lock = true
        REMOVE s._tkb_lock""",
        state_uid=state_uid,
        namespace=namespace,
    ).consume()
    # Step 2: Under the write lock, verify epoch has not advanced and bump it atomically.
    cas = tx.run(
        """MATCH (s:TKBSyncState {uid: $state_uid})
        WHERE s.epoch = $expected_epoch
        SET s.epoch = $expected_epoch + 1, s.snapshot_sha256 = $snapshot_sha256
        RETURN s.epoch AS new_epoch""",
        state_uid=state_uid,
        expected_epoch=expected_epoch,
        snapshot_sha256=snapshot_sha256,
    ).single()
    if cas is None:
        raise RuntimeError(
            f"stale Neo4j sync snapshot for namespace {namespace!r}; "
            "another sync already advanced this namespace"
        )
    expected = {}
    for group, label, key, _ in _NODES:
        rows = []
        for item in snapshot[group]:
            props = {
                k: json.dumps(v, ensure_ascii=False, sort_keys=True, allow_nan=False)
                if isinstance(v, dict)
                else v
                for k, v in item.items()
            }
            rows.append(dict(props, uid=f"{namespace}:{item[key]}", tkb_namespace=namespace))
        expected[group] = [row["uid"] for row in rows]
        tx.run(
            f"UNWIND $rows AS row MERGE (n:TKB{label} {{uid: row.uid}}) "
            f"SET n = row, n.tkb_active = true, n:{label} REMOVE n:TKBDetached",
            rows=rows,
        ).consume()
    for rel, label, key in _EDGES:
        # Match ownership properties inside MERGE so same-type external edges are never claimed.
        rows = [
            {
                "uid": f"{namespace}:{a['assertion_id']}",
                "target": f"{namespace}:{a[key]}" if a[key] else None,
            }
            for a in snapshot["assertions"]
        ]
        tx.run(
            f"""UNWIND $rows AS row MATCH (a:TKBAssertion {{uid:row.uid}})-[r:{rel}]->(old)
            WHERE r.tkb_managed = true AND r.tkb_namespace = $namespace
              AND (row.target IS NULL OR old.uid <> row.target)
            DELETE r""",
            rows=rows,
            namespace=namespace,
        ).consume()
        tx.run(
            f"""UNWIND $rows AS row MATCH (a:TKBAssertion {{uid:row.uid}}), (n:TKB{label} {{uid:row.target}})
            MERGE (a)-[r:{rel} {{tkb_managed: true, tkb_namespace: $namespace}}]->(n)""",
            rows=rows,
            namespace=namespace,
        ).consume()
    pruned = {}
    detached = {}
    for group, label, _, _ in reversed(_NODES):
        # 1) Remove ONLY relationships managed by this sync namespace on stale nodes.
        tx.run(
            f"""MATCH (n:TKB{label} {{tkb_namespace:$namespace}})
            WHERE NOT n.uid IN $uids
            MATCH (n)-[r]-()
            WHERE r.tkb_managed = true AND r.tkb_namespace = $namespace
            DELETE r""",
            namespace=namespace,
            uids=expected[group],
        ).consume()
        # 2) Delete stale nodes that have no remaining (external) relationships.
        del_summary = tx.run(
            f"""MATCH (n:TKB{label} {{tkb_namespace:$namespace}})
            WHERE NOT n.uid IN $uids AND NOT EXISTS {{ (n)-[]-() }}
            DELETE n""",
            namespace=namespace,
            uids=expected[group],
        ).consume()
        pruned[group] = del_summary.counters.nodes_deleted
        # 3) If external relationships remain on a stale node, keep its typed identity label TKB{label}
        #    so re-approval restores the same node in-place, while removing active projection label :{label}.
        det_record = tx.run(
            f"""MATCH (n:TKB{label} {{tkb_namespace:$namespace}})
            WHERE NOT n.uid IN $uids AND coalesce(n.tkb_active, true) = true AND EXISTS {{ (n)-[]-() }}
            REMOVE n:{label}
            SET n:TKBDetached, n.tkb_active = false
            RETURN count(n) AS n""",
            namespace=namespace,
            uids=expected[group],
        ).single()
        detached[group] = 0 if det_record is None else int(det_record["n"])
    return pruned, detached


def _read_approved_snapshot(db_path) -> dict:
    with sqlite_session(db_path, readonly=True) as conn:
        return fetch_approved_kg_snapshot(conn)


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
    if dry_run:
        snapshot = _read_approved_snapshot(db_path)
        counts = {k: len(v) for k, v in snapshot.items()}
        return {
            "backend": "neo4j",
            "dry_run": True,
            "namespace": namespace,
            "expected_counts": counts,
            "synced_counts": dict.fromkeys(counts, 0),
            "pruned_counts": dict.fromkeys(counts, 0),
            "detached_counts": dict.fromkeys(counts, 0),
        }

    resolved_uri = os.getenv("NEO4J_URI", "bolt://127.0.0.1:7687") if uri is None else uri
    target_key = f"driver:{id(driver)}" if driver is not None else resolved_uri
    state_uid = f"{namespace}:__sync_state__"
    try:
        if driver is None:
            try:
                from neo4j import GraphDatabase
            except ImportError as exc:
                raise ImportError(
                    "neo4j driver is not installed; install optional group via `uv sync --extra kg`"
                ) from exc

            manager = GraphDatabase.driver(
                resolved_uri,
                auth=(
                    os.getenv("NEO4J_USER", "neo4j") if user is None else user,
                    os.getenv("NEO4J_PASSWORD", "tensile_kb_local")
                    if password is None
                    else password,
                ),
            )
        else:
            manager = nullcontext(driver)
        with (
            _namespace_sync_lock(target_key, database, namespace),
            manager as client,
            client.session(database=database) as session,
        ):
            for _, label, _, constraint in _NODES:
                session.run(
                    f"CREATE CONSTRAINT {constraint} IF NOT EXISTS FOR (n:TKB{label}) REQUIRE n.uid IS UNIQUE"
                ).consume()
            session.run(_STATE_CONSTRAINT).consume()
            # Read Neo4j epoch BEFORE reading SQLite so any later revocation+sync B advances epoch
            # past base_epoch, guaranteeing A's CAS rejects a stale SQLite snapshot.
            base_epoch = _read_current_epoch(session, state_uid)
            snapshot = _read_approved_snapshot(db_path)
            counts = {k: len(v) for k, v in snapshot.items()}
            pruned_counts, detached_counts = session.execute_write(
                _project, snapshot, namespace, base_epoch, _snapshot_sha256(snapshot)
            )
    except ImportError:
        raise
    except Exception as exc:
        raise RuntimeError(f"Neo4j sync failed: {exc}") from exc
    return {
        "backend": "neo4j",
        "dry_run": False,
        "namespace": namespace,
        "expected_counts": counts,
        "synced_counts": counts.copy(),
        "pruned_counts": pruned_counts,
        "detached_counts": detached_counts,
    }
