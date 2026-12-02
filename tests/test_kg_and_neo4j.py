import csv
import json
import re
import sys
import threading
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import yaml
from typer.testing import CliRunner

from tensile_kb.cli import app
from tensile_kb.db.connection import sqlite_session
from tensile_kb.domain.enums import HumanVerdict
from tensile_kb.ingest.visual_csv import import_visual_csv
from tensile_kb.kg.neo4j_sync import sync_neo4j
from tensile_kb.kg.schema import KGSnapshotContract
from tensile_kb.kg.store import expand_kg, fetch_approved_kg_snapshot, import_kg_snapshot
from tensile_kb.knowledge.sources import ingest_standards
from tensile_kb.review import compute_experiment_evidence_sha256, record_human_verdict

SEED = Path("data/kg/kg_seed.example.yaml")
STANDARDS = Path("data/standards/standards_seed.yaml")


def test_community_version():
    assert (
        yaml.safe_load(Path("compose.yaml").read_text())["services"]["neo4j"]["image"]
        == "neo4j:5.26-community"
    )


def test_seed_cli(tmp_path):
    db = tmp_path / "kg.db"
    ingest_standards(db, STANDARDS, include_draft=True)
    runner = CliRunner()

    def run(*args):
        result = runner.invoke(app, ["kg", *args, "--db", str(db), "--json"])
        assert result.exit_code == 0, result.output
        return json.loads(result.stdout)

    assert run("import", "--file", str(SEED))["assertions_draft"] == 36
    assert run("expand", "ASTM")["matched_entities"] == []
    assert run("sync-neo4j", "--dry-run")["expected_counts"]["assertions"] == 0


@pytest.mark.parametrize(
    "bad",
    [
        {"strain_range": [2, 1]},
        {"temperature_c": float("nan")},
        {"strain_rate": float("inf")},
        {"strain_rate": "   "},
        {"strain_rate": True},
        {"extra": 1},
    ],
)
def test_bad_qualifiers(bad):
    from tensile_kb.kg.schema import KGQualifierContract

    with pytest.raises(ValueError):
        KGQualifierContract.model_validate(bad)


def test_qualifier_accepts_unit_strain_rate():
    from tensile_kb.kg.schema import KGQualifierContract

    q = KGQualifierContract.model_validate({"strain_rate": " 0.00025 s^-1 ", "temperature_c": 23.0})
    assert q.strain_rate == "0.00025 s^-1"
    assert q.temperature_c == 23.0
    assert KGQualifierContract.model_validate({"strain_rate": 1}).strain_rate == 1
    assert KGQualifierContract.model_validate({"strain_rate": 0.001}).strain_rate == 0.001


def dump(path, obj):
    path.write_text(yaml.safe_dump(obj, allow_unicode=True), "utf-8")
    return path


@pytest.fixture
def graph(tmp_path):
    db = tmp_path / "kg.db"
    standards = yaml.safe_load(STANDARDS.read_text())
    for s in standards["standards"]:
        s.update(review_status="human_approved", reviewer="fixture", reviewed_at="2025-01-01")
    ingest_standards(db, dump(tmp_path / "standards.yaml", standards))
    doc = yaml.safe_load(SEED.read_text())
    seed = KGSnapshotContract.model_validate(doc)
    assert len({e.category for e in seed.entities}) == 5
    assert {a.review_status for a in seed.assertions} == {"draft_unverified"}
    assert {a.source_id for a in seed.assertions} == {
        s["source_id"] for s in standards["standards"]
    }
    for a in doc["assertions"]:
        a.update(review_status="human_approved", reviewer="fixture")
    path = tmp_path / "kg.yaml"

    def save():
        return import_kg_snapshot(db, dump(path, doc))

    return db, doc, save


def test_approved_seed_and_rekey(graph):
    db, doc, save = graph
    doc["entities"][0]["aliases"] = [
        " Test  name ",
        "TEST name",
        "",
        doc["entities"][0]["canonical_name"],
    ]
    assert save()["assertions_approved"] == 36
    with sqlite_session(db) as c:
        first = fetch_approved_kg_snapshot(c)
        assert len(first["assertions"]) == 36
        assert save()["entities_removed"] == 0
        assert fetch_approved_kg_snapshot(c) == first
        # A destructive delete/insert would allocate a new SQLite rowid.
        identities = dict(c.execute("SELECT assertion_id,rowid FROM kg_assertions"))
        entity_rowid = c.execute(
            "SELECT rowid FROM kg_entities WHERE entity_id=?", (doc["entities"][1]["entity_id"],)
        ).fetchone()[0]
    doc["entities"][1]["properties"] = {"unit_test": True}
    e = doc["entities"][0]
    for name in (e["entity_id"], e["canonical_name"], "test name", "st  na"):
        answer = expand_kg(db, name)
        assert answer["backend"] == "sqlite"
        assert answer["matched_entities"][0]["aliases"] == ["Test  name"]
        assert len(answer["assertions"]) == 4
    assert len(expand_kg(db, "test name", direction="incoming")["assertions"]) == 1
    assert len(expand_kg(db, "test name", direction="outgoing")["assertions"]) == 3
    assert not expand_kg(db, "test name", category="curve_feature")["matched_entities"]
    assert not expand_kg(db, "test name", assertion_kind="literature_claim")["assertions"]
    assert expand_kg(db, "test name", limit=1)["clue_standard_codes"] == ["GB/T 228.1"]
    astm_hit = expand_kg(db, "ASTM D3039")
    assert astm_hit["matched_entities"][0]["entity_id"] == "method_astm_d3039"
    assert astm_hit["assertions"][0]["source"]["year"] == 2017
    old = e["entity_id"]
    e["entity_id"] = "renamed"
    for a in doc["assertions"]:
        for k in ("subject_id", "object_id"):
            if a[k] == old:
                a[k] = "renamed"
    assert save()["entities_removed"] == 1
    with sqlite_session(db) as c:
        assert dict(c.execute("SELECT assertion_id,rowid FROM kg_assertions")) == identities
        assert (
            c.execute(
                "SELECT rowid FROM kg_entities WHERE entity_id=?",
                (doc["entities"][1]["entity_id"],),
            ).fetchone()[0]
            == entity_rowid
        )
    doc.update(entities=[], assertions=[])
    assert save()["assertions_removed"] == 36


@pytest.mark.parametrize(
    "bad",
    [
        "predicate",
        "range",
        "loop",
        "alias",
        "duplicate",
        "path",
        "synthetic",
        "reviewer",
        "missing",
    ],
)
def test_invalid_snapshot(bad):
    d = yaml.safe_load(SEED.read_text())
    a = d["assertions"][0]
    if bad == "predicate":
        a["predicate"] = "imagines"
    if bad == "range":
        a["predicate"] = "specifies_feature"
    if bad == "loop":
        a["object_id"] = a["subject_id"]
    if bad == "missing":
        a["object_id"] = "absent"
    if bad == "alias":
        d["entities"][0]["aliases"] = [d["entities"][1]["canonical_name"]]
    if bad == "duplicate":
        d["entities"].append(d["entities"][0])
    if bad == "path":
        a["qualifiers"]["scope_note"] = "/home/example/input"
    if bad == "synthetic":
        a.update(
            assertion_kind="experimental_observation",
            source_kind=None,
            source_id=None,
            experiment_record_id="r",
            record_origin="synthetic_geometry",
        )
    if bad == "reviewer":
        a.update(review_status="human_approved", reviewer=" ")
    with pytest.raises(ValueError):
        KGSnapshotContract.model_validate(d)


@pytest.mark.parametrize("reason", ["draft_unverified", "rejected", "no chunks", "wrong chunk"])
def test_grounding_and_rollback(graph, reason):
    db, doc, save = graph
    a = doc["assertions"][-1]
    with sqlite_session(db) as c:
        if reason == "no chunks":
            c.execute("DELETE FROM retrieval_chunks WHERE source_id=?", (a["source_id"],))
        elif reason == "wrong chunk":
            a["qualifiers"]["chunk_id"] = c.execute(
                "SELECT chunk_id FROM retrieval_chunks WHERE source_id!=? LIMIT 1",
                (a["source_id"],),
            ).fetchone()[0]
        else:
            c.execute(
                "UPDATE knowledge_sources SET review_status=? WHERE source_id=?",
                (reason, a["source_id"]),
            )
    with pytest.raises(ValueError):
        save()
    with sqlite_session(db) as c:
        for table in ("kg_assertions", "kg_entities"):
            assert c.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


class _FakeTx:
    def __init__(self, driver: "FakeDriver"):
        self.driver = driver
        self.held_locks: set[str] = set()
        self.staged_nodes = None
        self.staged_edges = None
        self.staged_external_edges = None
        self.staged_detached = None
        self.staged_states = None

    def run(self, statement, **params):
        return self.driver._run_tx(self, statement, **params)


class FakeDriver:
    """Interpret the managed Cypher subset with per-state-node locks and typed node/edge models."""

    def __init__(self, *, before_write=None, after_state_lock=None):
        self.nodes = {}
        self.node_labels = {}
        self.edges = set()
        self.external_edges = []
        self.constraints = set()
        self.sync_states = {}
        self.before_write = before_write
        self.after_state_lock = after_state_lock
        self._meta_lock = threading.Lock()
        self._state_locks: dict[str, threading.Lock] = {}

    def add_external_edge(
        self,
        src: tuple[str, str] | str,
        rel: str,
        dst: tuple[str, str],
        props: dict | None = None,
    ) -> None:
        with self._meta_lock:
            assert dst in self.nodes, f"missing target node {dst}"
            if isinstance(src, tuple):
                assert src in self.nodes, f"missing source node {src}"
            self.external_edges.append((src, rel, dst, dict(props or {})))

    def _get_state_lock(self, uid: str) -> threading.Lock:
        with self._meta_lock:
            return self._state_locks.setdefault(uid, threading.Lock())

    def session(self, *, database):
        return nullcontext(self)

    def run(self, statement, **params):
        q = " ".join(statement.split())
        single_row = None
        with self._meta_lock:
            if q.startswith("CREATE CONSTRAINT "):
                m = re.fullmatch(
                    r"CREATE CONSTRAINT (\w+) IF NOT EXISTS FOR \(n:(TKB\w+)\) REQUIRE n.uid IS UNIQUE",
                    q,
                )
                assert m, q
                self.constraints.add(m[2])
            elif q == "MATCH (s:TKBSyncState {uid: $state_uid}) RETURN s.epoch AS epoch":
                assert "TKBSyncState" in self.constraints
                state = self.sync_states.get(params["state_uid"])
                single_row = None if state is None else {"epoch": state["epoch"]}
            else:
                raise AssertionError(q)
        return SimpleNamespace(
            consume=lambda: SimpleNamespace(counters=SimpleNamespace(nodes_deleted=0)),
            single=lambda: single_row,
        )

    def execute_write(self, callback, *args):
        if self.before_write is not None:
            self.before_write(self, *args)
        tx = _FakeTx(self)
        try:
            result = callback(tx, *args)
            with self._meta_lock:
                if tx.staged_nodes is not None:
                    self.nodes = tx.staged_nodes
                    self.node_labels = tx.staged_detached
                    self.edges = tx.staged_edges
                    self.external_edges = tx.staged_external_edges
                    self.sync_states = tx.staged_states
            return result
        finally:
            for uid in list(tx.held_locks):
                self._get_state_lock(uid).release()
            tx.held_locks.clear()

    def _has_any_edge(self, tx: _FakeTx, key: tuple[str, str]) -> bool:
        if any(e[2] == key or ("TKBAssertion", e[0]) == key for e in tx.staged_edges):
            return True
        return any(ext[2] == key or ext[0] == key for ext in tx.staged_external_edges)

    def _run_tx(self, tx: _FakeTx, statement, **params):
        q = " ".join(statement.split())
        count = 0
        single_row = None
        assert "DETACH DELETE" not in q, "DETACH DELETE would destroy external relationships"
        if "MERGE (s:TKBSyncState" in q:
            assert "SET s._tkb_lock = true" in q and "REMOVE s._tkb_lock" in q
            assert "WHERE s.epoch" not in q, "must acquire write lock before checking epoch"
            with self._meta_lock:
                assert "TKBSyncState" in self.constraints
            uid = params["state_uid"]
            lock = self._get_state_lock(uid)
            lock.acquire()
            tx.held_locks.add(uid)
            with self._meta_lock:
                tx.staged_nodes = deepcopy(self.nodes)
                tx.staged_detached = deepcopy(self.node_labels)
                tx.staged_edges = self.edges.copy()
                tx.staged_external_edges = deepcopy(self.external_edges)
                tx.staged_states = deepcopy(self.sync_states)
                tx.staged_states.setdefault(
                    uid,
                    {"tkb_namespace": params["namespace"], "epoch": 0, "snapshot_sha256": None},
                )
            if self.after_state_lock is not None:
                self.after_state_lock(self, uid)
        elif "MATCH (s:TKBSyncState {uid: $state_uid}) WHERE s.epoch = $expected_epoch" in q:
            uid = params["state_uid"]
            assert uid in tx.held_locks, "epoch checked without holding TKBSyncState write lock"
            state = tx.staged_states[uid]
            if state["epoch"] == params["expected_epoch"]:
                state["epoch"] = params["expected_epoch"] + 1
                state["snapshot_sha256"] = params["snapshot_sha256"]
                single_row = {"new_epoch": state["epoch"]}
        elif "SET n = row, n.tkb_active = true" in q:
            m = re.search(r"MERGE \(n:(TKB(\w+)) \{uid: row.uid\}\)", q)
            assert m and "REMOVE n:TKBDetached" in q, q
            id_label, active_label = m[1], m[2]
            with self._meta_lock:
                assert id_label in self.constraints
            for row in params["rows"]:
                key = (id_label, row["uid"])
                tx.staged_nodes[key] = dict(row, tkb_active=True)
                labels = tx.staged_detached.setdefault(key, {id_label})
                labels.add(active_label)
                labels.discard("TKBDetached")
        elif "UNWIND $rows AS row MATCH (a:TKBAssertion" in q and "DELETE r" in q:
            rel = re.search(r"\[r:(\w+)\]", q)[1]
            assert (
                "r.tkb_managed = true" in q
                and "r.tkb_namespace = $namespace" in q
                and "old.uid <> row.target" in q
                and "row.target IS NULL" in q
            )
            ns = params["namespace"]
            for row in params["rows"]:
                tx.staged_edges -= {
                    e
                    for e in tx.staged_edges
                    if e[:2] == (row["uid"], rel)
                    and e[2][1] != row["target"]
                    and e[3] == ns
                }
        elif "MERGE (a)-[r:" in q:
            m = re.search(
                r"MERGE \(a\)-\[r:(\w+) \{tkb_managed: true, tkb_namespace: \$namespace\}\]->\(n\)",
                q,
            )
            assert m, f"MERGE must include ownership properties to avoid claiming external edges: {q}"
            rel = m[1]
            label = re.search(r"\(n:(\w+) \{uid:row.target\}", q)[1]
            ns = params["namespace"]
            for row in params["rows"]:
                key = label, row["target"]
                if key in tx.staged_nodes and ("TKBAssertion", row["uid"]) in tx.staged_nodes:
                    tx.staged_edges.add((row["uid"], rel, key, ns))
        elif "MATCH (n)-[r]-() WHERE r.tkb_managed = true AND r.tkb_namespace = $namespace DELETE r" in q:
            label = re.search(r"MATCH \(n:(\w+) \{tkb_namespace:\$namespace\}\)", q)[1]
            ns = params["namespace"]
            stale = {
                key
                for key, node in tx.staged_nodes.items()
                if key[0] == label and node["tkb_namespace"] == ns and key[1] not in params["uids"]
            }
            tx.staged_edges -= {
                e
                for e in tx.staged_edges
                if e[3] == ns and (e[2] in stale or ("TKBAssertion", e[0]) in stale)
            }
        elif "AND NOT EXISTS { (n)-[]-() } DELETE n" in q:
            label = re.search(r"MATCH \(n:(\w+) \{tkb_namespace:\$namespace\}\)", q)[1]
            ns = params["namespace"]
            for key, node in tx.staged_nodes.copy().items():
                if (
                    key[0] == label
                    and node["tkb_namespace"] == ns
                    and key[1] not in params["uids"]
                    and not self._has_any_edge(tx, key)
                ):
                    del tx.staged_nodes[key]
                    tx.staged_detached.pop(key, None)
                    count += 1
        elif "REMOVE n:" in q and "SET n:TKBDetached" in q:
            m = re.search(r"MATCH \(n:(TKB(\w+)) \{tkb_namespace:\$namespace\}\)", q)
            assert m and "coalesce(n.tkb_active, true) = true" in q, q
            id_label, active_label = m[1], m[2]
            assert f"REMOVE n:{active_label} " in q and f"REMOVE n:{id_label}" not in q, q
            ns = params["namespace"]
            detached_n = 0
            for key, node in tx.staged_nodes.items():
                if (
                    key[0] == id_label
                    and node["tkb_namespace"] == ns
                    and key[1] not in params["uids"]
                    and node.get("tkb_active", True)
                    and self._has_any_edge(tx, key)
                ):
                    node["tkb_active"] = False
                    tx.staged_detached[key].discard(active_label)
                    tx.staged_detached[key].add("TKBDetached")
                    detached_n += 1
            single_row = {"n": detached_n}
        else:
            raise AssertionError(q)
        return SimpleNamespace(
            consume=lambda: SimpleNamespace(counters=SimpleNamespace(nodes_deleted=count)),
            single=lambda: single_row,
        )


def test_sync_lifecycle(graph):
    db, doc, save = graph
    a, b = doc["assertions"][:2]
    doc["assertions"] = [a, b]
    save()
    driver = FakeDriver()

    def sync(ns="local"):
        return sync_neo4j(db, driver=driver, namespace=ns)

    sync("other")
    other = deepcopy(driver.nodes), driver.edges.copy()
    sync()
    before = deepcopy(driver.nodes), driver.edges.copy()
    assert len(before[1]) == 12
    assert not any(sync()["pruned_counts"].values())
    assert before == (driver.nodes, driver.edges)
    # Mutate both targets; keep the old targets alive via b so prune cannot mask stale edges.
    e8_quote = next(
        s["scope_summary"]
        for s in yaml.safe_load(STANDARDS.read_text())["standards"]
        if s["source_id"] == "std_astm_e8_e8m"
    )
    a.update(
        subject_id=b["subject_id"],
        predicate=b["predicate"],
        object_id=b["object_id"],
        source_id="std_astm_e8_e8m",
        evidence_locator="scope_summary",
        evidence_quote=e8_quote,
    )
    save()
    sync()
    outgoing = {
        (rel, key[1]) for uid, rel, key, _ in driver.edges if uid == "local:" + a["assertion_id"]
    }
    assert outgoing == {
        ("SUBJECT", "local:" + a["subject_id"]),
        ("OBJECT", "local:" + a["object_id"]),
        ("SUPPORTED_BY", "local:std_astm_e8_e8m"),
    }
    with sqlite_session(db) as c:
        c.execute(
            "UPDATE knowledge_sources SET review_status='rejected' WHERE source_id=?",
            (a["source_id"],),
        )
    b["review_status"] = "draft_unverified"
    with sqlite_session(db) as c:
        c.execute(
            "UPDATE kg_assertions SET review_status='draft_unverified' WHERE assertion_id=?",
            (b["assertion_id"],),
        )
    assert expand_kg(db, a["subject_id"])["matched_entities"] == []
    report = sync()
    assert report["synced_counts"]["assertions"] == 0 and report["pruned_counts"]["assertions"] == 2
    assert other == (driver.nodes, driver.edges)


@pytest.mark.parametrize(
    "query,kwargs",
    [
        (" ", {}),
        ("x", {"direction": "left"}),
        ("x", {"limit": 0}),
        ("x", {"category": "any"}),
        ("x", {"assertion_kind": "any"}),
    ],
)
def test_expand_rejects_bad_options(tmp_path, query, kwargs):
    with pytest.raises(ValueError):
        expand_kg(tmp_path / "absent.db", query, **kwargs)


def test_driver_failure_and_dry_run(graph, monkeypatch):
    db, _, save = graph
    save()
    monkeypatch.setitem(sys.modules, "neo4j", None)
    assert sync_neo4j(db, dry_run=True)["expected_counts"]["assertions"] == 36
    with pytest.raises(ImportError, match="uv sync --extra kg"):
        sync_neo4j(db)

    class Unreachable:
        def session(self, **kwargs):
            raise OSError("unreachable")

    with pytest.raises(RuntimeError, match="unreachable"):
        sync_neo4j(db, driver=Unreachable())


@pytest.mark.parametrize("origin,verdict", [
    ("real_experiment", HumanVerdict.VALID),
    ("real_experiment", HumanVerdict.INVALID),
    ("public_dataset", HumanVerdict.INCONCLUSIVE),
])
def test_observation_and_literature(graph, origin, verdict):
    db, doc, save = graph
    modality = "video_only" if origin == "real_experiment" else "public_curve_only"
    obs, claim = doc["assertions"][:2]
    paper_text = f"Section 3.2: {claim['evidence_quote']} (verified OA paper excerpt)."
    with sqlite_session(db) as c:
        c.execute(
            "INSERT INTO datasets(dataset_id,name,data_modality,origin) VALUES(?,?,?,?)",
            ("ds", "fixture", modality, origin),
        )
        c.execute(
            "INSERT INTO ingest_batches(batch_id,dataset_id,importer_version,status) VALUES('batch','ds','fixture','succeeded')"
        )
        c.execute(
            "INSERT INTO experiment_records(record_id,dataset_id,batch_id,source_record_id,data_modality,origin,material_class,strain_method) VALUES('r','ds','batch','1',?,?,'metal',?)",
            (modality, origin, "unknown" if origin == "public_dataset" else "none"),
        )
        c.execute(
            "INSERT INTO validity_reviews(review_id,record_id,entry_kind,flag_code,rule_version,rationale) VALUES('auto::1','r','auto_flag','grip_region_failure','v1','auto flag only')"
        )
        c.execute(
            "INSERT INTO knowledge_sources(source_id,source_kind,title,doi,review_status,reviewer,reviewed_at) VALUES('paper','oa_paper','fixture','10.1234/fixture','human_approved','fixture','2025-01-01')"
        )
        c.execute(
            "INSERT INTO retrieval_chunks(chunk_id,source_id,chunk_index,origin_type,content,content_sha256,chunker_version) VALUES('chunk','paper',0,'manual_summary',?,?,'test')",
            (paper_text, "0" * 64),
        )
    with sqlite_session(db, readonly=True) as c:
        rec_sha = compute_experiment_evidence_sha256(c, "r")
    doc["assertions"] = [obs, claim]
    obs.update(
        assertion_kind="experimental_observation",
        source_kind=None,
        source_id=None,
        experiment_record_id="r",
        record_origin=origin,
        qualifiers={},
    )
    claim.update(
        assertion_kind="literature_claim",
        source_kind="oa_paper",
        source_id="paper",
        qualifiers={"chunk_id": "chunk"},
    )
    # Missing explicit experiment_evidence_sha256 on human_approved experimental_observation must fail.
    with pytest.raises(ValueError, match="experiment_evidence_sha256"):
        save()
    obs["qualifiers"] = {"experiment_evidence_sha256": rec_sha}
    # Unreviewed experiment record (auto_flag only, no human_verdict) must be rejected on import.
    with pytest.raises(ValueError, match="lacks human review"):
        save()
    # Even if inserted directly into SQLite without human review, both projections hide it.
    obs_draft = deepcopy(obs)
    obs_draft["review_status"] = "draft_unverified"
    doc["assertions"] = [obs_draft]
    save()
    with sqlite_session(db) as c:
        c.execute(
            "UPDATE kg_assertions SET review_status='human_approved', reviewer='direct' WHERE assertion_id=?",
            (obs["assertion_id"],),
        )
    assert expand_kg(db, obs["object_id"])["assertions"] == []
    assert sync_neo4j(db, dry_run=True)["expected_counts"]["assertions"] == 0

    # Once human-reviewed (regardless of valid/invalid/inconclusive verdict), both projections include it.
    record_human_verdict(
        db,
        record_id="r",
        verdict=verdict,
        reviewer="reviewer_a",
        rationale="checked specimen record",
    )
    doc["assertions"] = [obs, claim]
    save()
    answer = expand_kg(db, obs["object_id"])
    assert answer["clue_source_ids"] == ["paper"] and answer["clue_dois"] == ["10.1234/fixture"]
    assert answer["assertions"][0]["experiment_record"]["origin"] == origin
    assert answer["assertions"][0]["experiment_record"]["data_modality"] == modality
    assert answer["assertions"][0]["experiment_record"]["effective_human_verdict"] == verdict.value
    assert answer["assertions"][0]["experiment_record"]["effective_reviewer"] == "reviewer_a"
    driver = FakeDriver()
    sync_neo4j(db, driver=driver)
    assert any(edge[1] == "OBSERVED_IN" for edge in driver.edges)
    obs["review_status"] = "rejected"
    doc["assertions"].remove(claim)
    save()
    assert sync_neo4j(db, driver=driver)["pruned_counts"]["experiment_records"] == 1
    assert not driver.nodes and not driver.edges


def test_duplicate_yaml_key_rejected_without_data_loss(graph, tmp_path):
    db, doc, save = graph
    save()
    with sqlite_session(db, readonly=True) as c:
        before_entities = c.execute("SELECT COUNT(*) FROM kg_entities").fetchone()[0]
        before_assertions = c.execute("SELECT COUNT(*) FROM kg_assertions").fetchone()[0]
    assert before_assertions == 36

    dup_top = tmp_path / "dup_top.yaml"
    dup_top.write_text(
        yaml.safe_dump(doc, allow_unicode=True) + "\nassertions: []\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="duplicate YAML mapping key"):
        import_kg_snapshot(db, dup_top)

    dup_nested = tmp_path / "dup_nested.yaml"
    dup_nested.write_text(
        "entities:\n  - entity_id: e1\n    category: curve_feature\n    canonical_name: A\n    canonical_name: B\nassertions: []\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="duplicate YAML mapping key"):
        import_kg_snapshot(db, dup_nested)

    merge_yaml = tmp_path / "merge_key.yaml"
    merge_yaml.write_text(
        "defaults: &base\n  category: curve_feature\nentities:\n  - <<: *base\n    entity_id: e1\n    canonical_name: A\nassertions: []\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="merge key"):
        import_kg_snapshot(db, merge_yaml)

    with sqlite_session(db, readonly=True) as c:
        assert c.execute("SELECT COUNT(*) FROM kg_entities").fetchone()[0] == before_entities
        assert c.execute("SELECT COUNT(*) FROM kg_assertions").fetchone()[0] == before_assertions


def test_snapshot_read_is_single_sqlite_transaction(graph, tmp_path, monkeypatch):
    import tensile_kb.kg.store as store_mod

    db, doc, save = graph
    a1 = next(a for a in doc["assertions"] if a["assertion_id"] == "std_gbt_228_1_2021_rule_1")
    a2 = next(a for a in doc["assertions"] if a["assertion_id"] == "std_gbt_1040_1_2018_rule_3")
    doc["assertions"] = [a1, a2]
    save()
    with sqlite_session(db, readonly=True) as c:
        baseline = fetch_approved_kg_snapshot(c)
    expected_hashes = {
        a["assertion_id"]: a["evidence_chunk_sha256s"] for a in baseline["assertions"]
    }
    assert len(expected_hashes) == 2

    orig_find = store_mod._find_supporting_chunks
    calls = {"n": 0}

    def interleave_rewrite(*args, **kwargs):
        result = orig_find(*args, **kwargs)
        calls["n"] += 1
        if calls["n"] == 1:
            # Commit a rewrite removing both quotes via an independent connection mid-snapshot.
            standards = yaml.safe_load(STANDARDS.read_text())
            for s in standards["standards"]:
                s.update(
                    review_status="human_approved", reviewer="fixture", reviewed_at="2025-01-01"
                )
                if s["source_id"] == "std_gbt_228_1_2021":
                    s["scope_summary"] = "已改写摘要（删除旧引文）。"
                if s["source_id"] == "std_gbt_1040_1_2018":
                    s["validity_notes"] = "已改写说明（删除旧引文）。"
            ingest_standards(db, dump(tmp_path / "rewritten_both.yaml", standards))
        return result

    with monkeypatch.context() as patch:
        patch.setattr(store_mod, "_find_supporting_chunks", interleave_rewrite)
        with sqlite_session(db, readonly=True) as c:
            mid = fetch_approved_kg_snapshot(c)
    assert {a["assertion_id"]: a["evidence_chunk_sha256s"] for a in mid["assertions"]} == expected_hashes

    # Next read after commit sees neither rewritten assertion.
    with sqlite_session(db, readonly=True) as c:
        after = fetch_approved_kg_snapshot(c)
    assert after["assertions"] == []
    assert expand_kg(db, "GB/T 228.1")["assertions"] == []
    assert expand_kg(db, "夹持处断裂")["assertions"] == []


def test_evidence_chunk_grounding_and_rewrite_pruning(graph, tmp_path):
    db, doc, save = graph
    rule_scope = next(a for a in doc["assertions"] if a["assertion_id"] == "std_gbt_228_1_2021_rule_1")
    rule_untouched = next(
        a for a in doc["assertions"] if a["assertion_id"] == "std_gbt_1040_1_2018_rule_3"
    )

    # Same-source wrong chunk (validity_notes chunk for a scope_summary quote) must be rejected.
    with sqlite_session(db, readonly=True) as c:
        wrong_same_source_chunk = c.execute(
            "SELECT chunk_id FROM retrieval_chunks WHERE source_id=? AND section_path='validity_notes'",
            (rule_scope["source_id"],),
        ).fetchone()[0]
    bad_doc = deepcopy(doc)
    bad_rule = deepcopy(rule_scope)
    bad_rule["qualifiers"]["chunk_id"] = wrong_same_source_chunk
    bad_doc["assertions"] = [bad_rule]
    with pytest.raises(ValueError, match="supporting retrieval chunk"):
        import_kg_snapshot(db, dump(tmp_path / "bad_chunk.yaml", bad_doc))

    # Import both approved assertions and sync to Neo4j.
    doc["assertions"] = [rule_scope, rule_untouched]
    save()
    driver = FakeDriver()
    sync_neo4j(db, driver=driver, namespace="ns1")
    assert len([k for k in driver.nodes if k[0] == "TKBAssertion"]) == 2

    # Rewrite same-version scope_summary via ingest_standards (same source_id and chunk_id), removing the quote.
    standards = yaml.safe_load(STANDARDS.read_text())
    for s in standards["standards"]:
        s.update(review_status="human_approved", reviewer="fixture", reviewed_at="2025-01-01")
        if s["source_id"] == "std_gbt_228_1_2021":
            s["scope_summary"] = "修订后的金属室温拉伸摘要（不再包含原句）。"
    ingest_standards(db, dump(tmp_path / "standards_rewritten.yaml", standards))

    # Rewritten evidence disappears from SQLite expand and is pruned from Neo4j; untouched remains visible.
    assert expand_kg(db, "GB/T 228.1")["assertions"] == []
    kept = expand_kg(db, "夹持处断裂")
    assert [a["assertion_id"] for a in kept["assertions"]] == ["std_gbt_1040_1_2018_rule_3"]
    report = sync_neo4j(db, driver=driver, namespace="ns1")
    assert report["synced_counts"]["assertions"] == 1
    assert report["pruned_counts"]["assertions"] == 1
    assert [
        uid for label, uid in driver.nodes if label == "TKBAssertion"
    ] == ["ns1:std_gbt_1040_1_2018_rule_3"]


def test_concurrent_sync_cannot_resurrect_revoked_assertions(graph, monkeypatch):
    import tensile_kb.kg.neo4j_sync as sync_mod

    db, doc, save = graph
    a = doc["assertions"][0]
    doc["assertions"] = [a]
    save()
    driver = FakeDriver()
    sync_neo4j(db, driver=driver, namespace="race")
    assert len([k for k in driver.nodes if k[0] == "TKBAssertion"]) == 1

    # Case 1: Two concurrent sessions (no shared local lock) hold the same base_epoch;
    # B acquires the TKBSyncState write lock first, prunes and commits; A blocks on the lock,
    # then sees the bumped epoch and is rejected without resurrecting the revoked assertion.
    b_locked = threading.Event()
    release_b = threading.Event()
    b_tid = None

    def pause_b_under_lock(_drv, _uid):
        if threading.get_ident() == b_tid:
            b_locked.set()
            assert release_b.wait(timeout=5)

    race_driver = FakeDriver(after_state_lock=pause_b_under_lock)
    sync_neo4j(db, driver=race_driver, namespace="race")
    initial_epoch = race_driver.sync_states["race:__sync_state__"]["epoch"]
    assert len([k for k in race_driver.nodes if k[0] == "TKBAssertion"]) == 1

    old_snap = sync_mod._read_approved_snapshot(db)
    with sqlite_session(db) as c:
        c.execute(
            "UPDATE kg_assertions SET review_status='rejected' WHERE assertion_id=?",
            (a["assertion_id"],),
        )
    new_snap = sync_mod._read_approved_snapshot(db)

    err_a: list[Exception] = []

    def tx_b():
        nonlocal b_tid
        b_tid = threading.get_ident()
        race_driver.execute_write(
            sync_mod._project, new_snap, "race", initial_epoch, sync_mod._snapshot_sha256(new_snap)
        )

    def tx_a():
        try:
            race_driver.execute_write(
                sync_mod._project,
                old_snap,
                "race",
                initial_epoch,
                sync_mod._snapshot_sha256(old_snap),
            )
        except Exception as exc:  # noqa: BLE001
            err_a.append(exc)

    tb = threading.Thread(target=tx_b)
    tb.start()
    assert b_locked.wait(timeout=5)
    ta = threading.Thread(target=tx_a)
    ta.start()
    release_b.set()
    tb.join(timeout=5)
    ta.join(timeout=5)
    assert len(err_a) == 1 and "stale Neo4j sync snapshot" in str(err_a[0])
    assert race_driver.sync_states["race:__sync_state__"]["epoch"] == initial_epoch + 1
    assert not race_driver.nodes and not race_driver.edges

    # Case 2: End-to-end sync_neo4j with interleaved external sync B fails closed.
    interleaved = {"done": False}
    orig_read = sync_mod._read_approved_snapshot
    with sqlite_session(db) as c:
        c.execute(
            "UPDATE kg_assertions SET review_status='human_approved', reviewer='fixture' WHERE assertion_id=?",
            (a["assertion_id"],),
        )
    sync_neo4j(db, driver=driver, namespace="race")

    def read_with_interleave(path):
        snap = orig_read(path)
        if not interleaved["done"]:
            interleaved["done"] = True
            with sqlite_session(db) as c:
                c.execute(
                    "UPDATE kg_assertions SET review_status='rejected' WHERE assertion_id=?",
                    (a["assertion_id"],),
                )
            with monkeypatch.context() as inner:
                inner.setattr(sync_mod, "_namespace_sync_lock", lambda *_: nullcontext())
                b_report = sync_neo4j(db, driver=driver, namespace="race")
                assert b_report["pruned_counts"]["assertions"] == 1
                assert not driver.nodes and not driver.edges
        return snap

    with monkeypatch.context() as patch:
        patch.setattr(sync_mod, "_read_approved_snapshot", read_with_interleave)
        with pytest.raises(RuntimeError, match="stale Neo4j sync snapshot"):
            sync_neo4j(db, driver=driver, namespace="race")
    assert not driver.nodes and not driver.edges

    # Case 3: Two in-process threads targeting same namespace are serialized end-to-end by the lock.
    with sqlite_session(db) as c:
        c.execute(
            "UPDATE kg_assertions SET review_status='human_approved', reviewer='fixture' WHERE assertion_id=?",
            (a["assertion_id"],),
        )
    a_entered = threading.Event()
    release_a = threading.Event()
    first_call = {"seen": False}

    def pause_first_write(_drv, *_args):
        if not first_call["seen"]:
            first_call["seen"] = True
            a_entered.set()
            assert release_a.wait(timeout=5)

    serial_driver = FakeDriver(before_write=pause_first_write)
    results = {}

    def run_a():
        results["a"] = sync_neo4j(db, driver=serial_driver, namespace="serial")

    def run_b():
        results["b"] = sync_neo4j(db, driver=serial_driver, namespace="serial")

    t_a = threading.Thread(target=run_a)
    t_a.start()
    assert a_entered.wait(timeout=5)
    with sqlite_session(db) as c:
        c.execute(
            "UPDATE kg_assertions SET review_status='rejected' WHERE assertion_id=?",
            (a["assertion_id"],),
        )
    t_b = threading.Thread(target=run_b)
    t_b.start()
    release_a.set()
    t_a.join(timeout=5)
    t_b.join(timeout=5)
    assert results["a"]["synced_counts"]["assertions"] == 1
    assert results["b"]["pruned_counts"]["assertions"] == 1
    assert not serial_driver.nodes and not serial_driver.edges


def test_yaml_date_entity_properties_roundtrip_and_invalid_type(graph, tmp_path):
    db, doc, save = graph
    doc["assertions"] = [doc["assertions"][0]]
    save()

    # Unquoted YAML date + nested string keys must import cleanly and roundtrip.
    yaml_text = yaml.safe_dump(doc, allow_unicode=True)
    yaml_text = yaml_text.replace(
        "canonical_name: GB/T 228.1\n",
        "canonical_name: GB/T 228.1\n  properties:\n    observed_on: 2025-01-01\n    nested:\n      note: ok\n",
        1,
    )
    date_path = tmp_path / "with_date.yaml"
    date_path.write_text(yaml_text, encoding="utf-8")
    runner = CliRunner()
    res = runner.invoke(app, ["kg", "import", "--file", str(date_path), "--db", str(db), "--json"])
    assert res.exit_code == 0, res.output
    hit = expand_kg(db, "GB/T 228.1")
    assert hit["matched_entities"][0]["properties"] == {
        "observed_on": "2025-01-01",
        "nested": {"note": "ok"},
    }
    sync_neo4j(db, driver=FakeDriver(), namespace="dates")

    # Colliding non-string nested YAML mapping keys (1 vs "1") must be rejected without altering stored snapshot.
    non_str_yaml = yaml.safe_dump(doc, allow_unicode=True).replace(
        "canonical_name: GB/T 228.1\n",
        'canonical_name: GB/T 228.1\n  properties:\n    nested:\n      1: numeric\n      "1": text\n',
        1,
    )
    non_str_path = tmp_path / "non_str_keys.yaml"
    non_str_path.write_text(non_str_yaml, encoding="utf-8")
    with pytest.raises(ValueError, match="mapping keys must be strings"):
        import_kg_snapshot(db, non_str_path)

    # Top-level or nested keys colliding after whitespace trimming ("code" vs "code ") must be rejected.
    padded_yaml = yaml.safe_dump(doc, allow_unicode=True).replace(
        "canonical_name: GB/T 228.1\n",
        'canonical_name: GB/T 228.1\n  properties:\n    code: original\n    "code ": replacement\n',
        1,
    )
    padded_path = tmp_path / "padded_keys.yaml"
    padded_path.write_text(padded_yaml, encoding="utf-8")
    with pytest.raises(ValueError, match="conflicting entity property key"):
        import_kg_snapshot(db, padded_path)

    nested_padded_yaml = yaml.safe_dump(doc, allow_unicode=True).replace(
        "canonical_name: GB/T 228.1\n",
        'canonical_name: GB/T 228.1\n  properties:\n    nested:\n      code: original\n      "code ": replacement\n',
        1,
    )
    nested_padded_path = tmp_path / "nested_padded_keys.yaml"
    nested_padded_path.write_text(nested_padded_yaml, encoding="utf-8")
    with pytest.raises(ValueError, match="conflicting entity property key"):
        import_kg_snapshot(db, nested_padded_path)

    # Non-finite float or non-JSON-serializable value must fail contract validation cleanly.
    bad = deepcopy(doc)
    bad["entities"][0]["properties"] = {"bad_num": float("nan")}
    with pytest.raises(ValueError, match="non-finite"):
        KGSnapshotContract.model_validate(bad)
    bad_obj = deepcopy(doc)
    bad_obj["entities"][0]["properties"] = {"bad_obj": object()}
    with pytest.raises(ValueError, match="JSON-serializable"):
        KGSnapshotContract.model_validate(bad_obj)
    assert expand_kg(db, "GB/T 228.1")["matched_entities"][0]["properties"] == {
        "observed_on": "2025-01-01",
        "nested": {"note": "ok"},
    }


def test_visual_csv_overwrite_invalidates_experiment_observation(tmp_path):
    db = tmp_path / "vis_kg.db"
    csv_path = tmp_path / "real_visual.csv"
    header = [
        "id",
        "video_path",
        "断裂时间点",
        "断裂模式",
        "材料类型",
        "清晰度",
        "断裂位置",
        "断裂帧数",
        "视频时长",
        "视频帧率",
        "视频总帧数",
        "has_fracture",
        "is_abnormal",
        "标注状态",
        "断裂帧_前",
        "断裂帧_后",
        "标注备注",
        "断裂状态",
        "异常_未夹紧",
        "异常_视频异常",
        "异常_爆炸性断裂",
        "现象_伸长",
        "现象_颈缩",
        "现象_开裂",
        "现象_界面分离",
        "断裂时间范围_下界",
        "断裂时间范围_上界",
        "现象_断后脱夹",
    ]

    def make_row(vid: str, unclamped: str) -> dict[str, str]:
        return dict(
            dict.fromkeys(header, ""),
            id=vid,
            video_path=f"videos/{vid}.mp4",
            材料类型="金属",
            断裂位置="标距内",
            标注状态="已完成",
            断裂状态="发生断裂",
            断裂模式="韧性断裂",
            异常_未夹紧=unclamped,
            异常_视频异常="否",
            异常_爆炸性断裂="否",
            现象_伸长="是",
            现象_颈缩="是",
            现象_开裂="否",
            现象_界面分离="否",
            现象_断后脱夹="否",
        )

    def write_csv(rows: list[dict[str, str]]) -> None:
        with csv_path.open("w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=header)
            writer.writeheader()
            writer.writerows(rows)

    write_csv([make_row("v1", "是"), make_row("v2", "是")])
    import_visual_csv(db, real_csv=csv_path)
    rec1 = "ds_visual_real_v1::v1"
    rec2 = "ds_visual_real_v1::v2"
    rev1 = record_human_verdict(db, record_id=rec1, verdict=HumanVerdict.INVALID, reviewer="r1", rationale="slip")
    rev2 = record_human_verdict(db, record_id=rec2, verdict=HumanVerdict.INVALID, reviewer="r1", rationale="slip")
    sha1 = json.loads(rev1["evidence_json"])["record_evidence_sha256"]
    sha2 = json.loads(rev2["evidence_json"])["record_evidence_sha256"]

    kg_doc = {
        "entities": [
            {"entity_id": "ent_slip", "category": "visual_phenomenon", "canonical_name": "夹持打滑"},
            {"entity_id": "ent_rev", "category": "failure_criterion", "canonical_name": "人工复核"},
        ],
        "assertions": [
            {
                "assertion_id": "obs_v1",
                "subject_id": "ent_slip",
                "predicate": "indicates_criterion",
                "object_id": "ent_rev",
                "assertion_kind": "experimental_observation",
                "experiment_record_id": rec1,
                "record_origin": "real_experiment",
                "evidence_locator": "异常_未夹紧",
                "evidence_quote": "v1 标注异常_未夹紧=是",
                "qualifiers": {"experiment_evidence_sha256": sha1},
                "review_status": "human_approved",
                "reviewer": "r1",
            },
            {
                "assertion_id": "obs_v2",
                "subject_id": "ent_slip",
                "predicate": "indicates_criterion",
                "object_id": "ent_rev",
                "assertion_kind": "experimental_observation",
                "experiment_record_id": rec2,
                "record_origin": "real_experiment",
                "evidence_locator": "异常_未夹紧",
                "evidence_quote": "v2 标注异常_未夹紧=是",
                "qualifiers": {"experiment_evidence_sha256": sha2},
                "review_status": "human_approved",
                "reviewer": "r1",
            },
        ],
    }
    kg_path = tmp_path / "vis_kg.yaml"
    import_kg_snapshot(db, dump(kg_path, kg_doc))
    driver = FakeDriver()
    sync_neo4j(db, driver=driver, namespace="vis")
    assert [a["assertion_id"] for a in expand_kg(db, "夹持打滑")["assertions"]] == ["obs_v1", "obs_v2"]
    assert len([k for k in driver.nodes if k[0] == "TKBAssertion"]) == 2

    # Overwrite v1 in-place ("是" -> "否") while leaving v2 unchanged and re-import CSV.
    write_csv([make_row("v1", "否"), make_row("v2", "是")])
    import_visual_csv(db, real_csv=csv_path)

    # Stale v1 observation disappears from expand_kg and is pruned from Neo4j; unchanged v2 stays visible.
    assert [a["assertion_id"] for a in expand_kg(db, "夹持打滑")["assertions"]] == ["obs_v2"]
    report = sync_neo4j(db, driver=driver, namespace="vis")
    assert report["synced_counts"]["assertions"] == 1
    assert report["pruned_counts"]["assertions"] == 1
    assert [uid for lbl, uid in driver.nodes if lbl == "TKBAssertion"] == ["vis:obs_v2"]

    # Adding a new human review on v1 and re-importing the UNCHANGED YAML must fail (no auto-rebinding!).
    rev1_new = record_human_verdict(
        db, record_id=rec1, verdict=HumanVerdict.VALID, reviewer="r2", rationale="rechecked"
    )
    sha1_new = json.loads(rev1_new["evidence_json"])["record_evidence_sha256"]
    assert sha1_new != sha1
    with pytest.raises(ValueError, match="experiment_evidence_sha256 does not match"):
        import_kg_snapshot(db, kg_path)
    assert [a["assertion_id"] for a in expand_kg(db, "夹持打滑")["assertions"]] == ["obs_v2"]

    # Only after updating the quote and binding the newly verified fingerprint does obs_v1 return.
    kg_doc["assertions"][0]["evidence_quote"] = "v1 更正后复核记录"
    kg_doc["assertions"][0]["qualifiers"]["experiment_evidence_sha256"] = sha1_new
    import_kg_snapshot(db, dump(kg_path, kg_doc))
    assert [a["assertion_id"] for a in expand_kg(db, "夹持打滑")["assertions"]] == ["obs_v1", "obs_v2"]


def test_curve_evidence_fingerprint_ignores_storage_path(tmp_path):
    from tensile_kb.db.connection import init_database

    db = tmp_path / "curve_fp.db"
    init_database(db)
    with sqlite_session(db) as c:
        c.execute(
            "INSERT INTO datasets(dataset_id,name,data_modality,origin) VALUES('ds_c','curve','public_curve_only','public_dataset')"
        )
        c.execute(
            "INSERT INTO ingest_batches(batch_id,dataset_id,importer_version,status) VALUES('b1','ds_c','v1','succeeded')"
        )
        c.execute(
            "INSERT INTO experiment_records(record_id,dataset_id,batch_id,source_record_id,data_modality,origin,material_class,strain_method) "
            "VALUES('rec_c','ds_c','b1','s1','public_curve_only','public_dataset','高分子','dic_2d')"
        )
        c.execute(
            "INSERT INTO curve_records(curve_id,record_id,data_modality,source_file_rel,file_sha256,point_count,"
            "stress_convention,strain_method,normalized_channels_path,normalized_channels_sha256,slope_point_count,"
            "linear_slope_mpa,linear_r2,slope_strain_range_json,peak_stress_mpa,strain_at_peak,load_drop_count,extractor_version) "
            "VALUES('crv_1','rec_c','public_curve_only','s1.csv',?,10,'engineering','dic_2d','var/normalized_channels/b1/s1.csv',?,5,"
            "3500.0,0.999,'[0.0005, 0.0025]',95.0,0.04,0,'v1')",
            ("a" * 64, "b" * 64),
        )
    rev = record_human_verdict(db, record_id="rec_c", verdict=HumanVerdict.VALID, reviewer="r1", rationale="ok")
    sha_before = json.loads(rev["evidence_json"])["record_evidence_sha256"]
    kg_doc = {
        "entities": [
            {"entity_id": "ent_peek", "category": "material_process", "canonical_name": "PEEK"},
            {"entity_id": "ent_peak", "category": "curve_feature", "canonical_name": "峰值应力"},
        ],
        "assertions": [
            {
                "assertion_id": "obs_crv",
                "subject_id": "ent_peek",
                "predicate": "exhibits_feature",
                "object_id": "ent_peak",
                "assertion_kind": "experimental_observation",
                "experiment_record_id": "rec_c",
                "record_origin": "public_dataset",
                "evidence_locator": "peak_stress_mpa",
                "evidence_quote": "peak_stress_mpa=95.0",
                "qualifiers": {"experiment_evidence_sha256": sha_before},
                "review_status": "human_approved",
                "reviewer": "r1",
            }
        ],
    }
    import_kg_snapshot(db, dump(tmp_path / "curve_kg.yaml", kg_doc))
    driver = FakeDriver()
    sync_neo4j(db, driver=driver, namespace="crv")
    assert len(expand_kg(db, "PEEK")["assertions"]) == 1

    # Simulate rebuilding identical normalized channels into a new batch directory path.
    with sqlite_session(db) as c:
        c.execute(
            "INSERT INTO ingest_batches(batch_id,dataset_id,importer_version,status) VALUES('b2','ds_c','v1','succeeded')"
        )
        c.execute("UPDATE experiment_records SET batch_id='b2' WHERE record_id='rec_c'")
        c.execute(
            "UPDATE curve_records SET normalized_channels_path='var/normalized_channels/b2/s1.csv' WHERE record_id='rec_c'"
        )
        sha_after = compute_experiment_evidence_sha256(c, "rec_c")
    assert sha_after == sha_before
    assert len(expand_kg(db, "PEEK")["assertions"]) == 1
    assert sync_neo4j(db, driver=driver, namespace="crv")["pruned_counts"]["assertions"] == 0


@pytest.mark.curves
def test_curve_rebuild_new_batch_path_preserves_kg_visibility(tmp_path):
    pytest.importorskip("numpy")
    from tensile_kb.ingest.curves import import_curves

    db = tmp_path / "curve_real.db"
    in_dir = tmp_path / "curves_in"
    in_dir.mkdir()
    ch_dir = tmp_path / "channels"
    curve_csv = in_dir / "peek_01.csv"
    lines = ["strain,stress_mpa"] + [f"{i * 0.001:.4f},{i * 3.5:.4f}" for i in range(1, 21)]
    curve_csv.write_text("\n".join(lines) + "\n", encoding="utf-8")
    cfg = dump(
        tmp_path / "curve_cfg.yaml",
        {
            "dataset_id": "ds_curve_rebuild",
            "name": "PEEK curve rebuild fixture",
            "source_uri": "https://example.org/curve_rebuild",
            "data_modality": "public_curve_only",
            "origin": "public_dataset",
            "file_glob": "*.csv",
            "material_class": "高分子",
            "stress_convention": "engineering",
            "strain_method": "dic_2d",
            "columns": {
                "strain": {"source_column": "strain", "unit": "ratio"},
                "stress_mpa": {"source_column": "stress_mpa", "unit": "MPa"},
            },
            "extraction": {"strain_range": [0.001, 0.01]},
        },
    )
    import_curves(db, cfg, in_dir, channels_dir=ch_dir)
    with sqlite_session(db, readonly=True) as c:
        rec_id, path_before = c.execute(
            "SELECT record_id, normalized_channels_path FROM curve_records"
        ).fetchone()
    rev = record_human_verdict(db, record_id=rec_id, verdict=HumanVerdict.VALID, reviewer="r1", rationale="ok")
    sha_before = json.loads(rev["evidence_json"])["record_evidence_sha256"]
    kg_doc = {
        "entities": [
            {"entity_id": "ent_peek", "category": "material_process", "canonical_name": "PEEK"},
            {"entity_id": "ent_slope", "category": "curve_feature", "canonical_name": "线性段斜率"},
        ],
        "assertions": [
            {
                "assertion_id": "obs_rebuild",
                "subject_id": "ent_peek",
                "predicate": "exhibits_feature",
                "object_id": "ent_slope",
                "assertion_kind": "experimental_observation",
                "experiment_record_id": rec_id,
                "record_origin": "public_dataset",
                "evidence_locator": "linear_slope_mpa",
                "evidence_quote": "linear_slope_mpa=3500",
                "qualifiers": {"experiment_evidence_sha256": sha_before},
                "review_status": "human_approved",
                "reviewer": "r1",
            }
        ],
    }
    import_kg_snapshot(db, dump(tmp_path / "rebuild_kg.yaml", kg_doc))
    driver = FakeDriver()
    sync_neo4j(db, driver=driver, namespace="crv_real")

    # Delete the normalized artifact on disk and re-import the exact same file & config.
    (db.parent / path_before).unlink()
    import_curves(db, cfg, in_dir, channels_dir=ch_dir)
    with sqlite_session(db, readonly=True) as c:
        path_after = c.execute(
            "SELECT normalized_channels_path FROM curve_records WHERE record_id=?", (rec_id,)
        ).fetchone()[0]
        sha_after = compute_experiment_evidence_sha256(c, rec_id)
    assert path_after != path_before
    assert sha_after == sha_before
    assert [a["assertion_id"] for a in expand_kg(db, "PEEK")["assertions"]] == ["obs_rebuild"]
    assert sync_neo4j(db, driver=driver, namespace="crv_real")["pruned_counts"]["assertions"] == 0


def test_sync_prunes_owned_edges_and_preserves_external_edges(graph):
    db, doc, save = graph
    a = doc["assertions"][0]
    doc["assertions"] = [a]
    save()
    driver = FakeDriver()
    sync_neo4j(db, driver=driver, namespace="ns_ext")
    assertion_key = ("TKBAssertion", f"ns_ext:{a['assertion_id']}")
    entity_key = ("TKBEntity", f"ns_ext:{a['subject_id']}")

    # 1) Same-type, same-endpoint external edge (SUBJECT) must coexist without being claimed or deleted.
    driver.add_external_edge(assertion_key, "SUBJECT", entity_key, props={"owner": "external_app"})
    driver.add_external_edge("ext_app_node", "LINKS_TO", entity_key, props={"owner": "external_app"})
    edge_count_before = len(driver.edges)
    sync_neo4j(db, driver=driver, namespace="ns_ext")
    assert len(driver.edges) == edge_count_before
    assert len(driver.external_edges) == 2

    # 2) Revoking the last assertion removes ONLY managed edges and retires nodes in-place without duplicating identity.
    a["review_status"] = "rejected"
    save()
    report = sync_neo4j(db, driver=driver, namespace="ns_ext")
    assert report["detached_counts"]["entities"] == 1
    assert report["detached_counts"]["assertions"] == 1
    assert driver.edges == set()
    assert driver.external_edges == [
        (assertion_key, "SUBJECT", entity_key, {"owner": "external_app"}),
        ("ext_app_node", "LINKS_TO", entity_key, {"owner": "external_app"}),
    ]
    assert "Entity" not in driver.node_labels[entity_key]
    assert "TKBEntity" in driver.node_labels[entity_key]
    assert driver.nodes[entity_key]["tkb_active"] is False

    # Re-syncing while revoked is idempotent (detached_counts == 0).
    assert sync_neo4j(db, driver=driver, namespace="ns_ext")["detached_counts"]["entities"] == 0

    # 3) Re-approving restores the EXACT same node in-place (no duplicate UID node); external edge stays attached.
    a["review_status"] = "human_approved"
    save()
    sync_neo4j(db, driver=driver, namespace="ns_ext")
    assert sum(1 for k in driver.nodes if k == entity_key) == 1
    assert "Entity" in driver.node_labels[entity_key]
    assert "TKBDetached" not in driver.node_labels[entity_key]
    assert driver.nodes[entity_key]["tkb_active"] is True
    assert driver.external_edges == [
        (assertion_key, "SUBJECT", entity_key, {"owner": "external_app"}),
        ("ext_app_node", "LINKS_TO", entity_key, {"owner": "external_app"}),
    ]


@pytest.mark.neo4j
def test_live_projection(graph):
    import os

    import tensile_kb.kg.neo4j_sync as sync_mod

    if not os.getenv("TKB_TEST_NEO4J"):
        pytest.skip("set TKB_TEST_NEO4J to enable live integration")
    neo = pytest.importorskip("neo4j")
    db, doc, save = graph
    save()
    namespace = "test_" + uuid4().hex
    state_uid = f"{namespace}:__sync_state__"
    ext_node_uid = f"ext_app_{uuid4().hex}"
    ext_entity_uid = f"{namespace}:{doc['assertions'][0]['subject_id']}"
    ext_assertion_uid = f"{namespace}:{doc['assertions'][1]['assertion_id']}"
    ext_assertion_sub_uid = f"{namespace}:{doc['assertions'][1]['subject_id']}"
    with neo.GraphDatabase.driver(
        os.getenv("NEO4J_URI", "bolt://127.0.0.1:7687"),
        auth=(os.getenv("NEO4J_USER", "neo4j"), os.getenv("NEO4J_PASSWORD", "tensile_kb_local")),
        connection_timeout=2,
    ) as driver:
        try:
            driver.verify_connectivity()
        except neo.exceptions.ServiceUnavailable:
            pytest.skip("local Neo4j unavailable")
        try:
            sync_neo4j(db, driver=driver, namespace=namespace)
            sync_neo4j(db, driver=driver, namespace=namespace)
            with driver.session(database="neo4j") as session:
                assert (
                    session.run(
                        "MATCH (:TKBAssertion {tkb_namespace:$ns})-[r]->() RETURN count(r) AS n",
                        ns=namespace,
                    ).single()["n"]
                    == 108
                )
                base_epoch = sync_mod._read_current_epoch(session, state_uid)

            # Dual-session live concurrency regression: B commits pruning while A blocks on
            # TKBSyncState write lock with the same base_epoch; A must be rejected and epoch bumps once.
            old_snap = sync_mod._read_approved_snapshot(db)
            revoked_id = doc["assertions"][0]["assertion_id"]
            with sqlite_session(db) as c:
                c.execute(
                    "UPDATE kg_assertions SET review_status='rejected' WHERE assertion_id=?",
                    (revoked_id,),
                )
            new_snap = sync_mod._read_approved_snapshot(db)
            err_a: list[Exception] = []
            a_started = threading.Event()

            import time

            tx_tag = f"tx_a_{uuid4().hex}"

            with (
                driver.session(database="neo4j") as sb,
                driver.session(database="neo4j") as sa,
                driver.session(database="neo4j") as sobs,
            ):
                tx_b = sb.begin_transaction()
                try:
                    sync_mod._project(
                        tx_b, new_snap, namespace, base_epoch, sync_mod._snapshot_sha256(new_snap)
                    )

                    def run_tx_a():
                        tx_a = sa.begin_transaction(metadata={"tkb_test_tx": tx_tag})
                        try:
                            a_started.set()
                            sync_mod._project(
                                tx_a,
                                old_snap,
                                namespace,
                                base_epoch,
                                sync_mod._snapshot_sha256(old_snap),
                            )
                            tx_a.commit()
                        except Exception as exc:  # noqa: BLE001
                            tx_a.rollback()
                            err_a.append(exc)

                    t_a = threading.Thread(target=run_tx_a)
                    t_a.start()
                    assert a_started.wait(timeout=5)
                    deadline = time.monotonic() + 5.0
                    a_blocked = False
                    while time.monotonic() < deadline:
                        rows = sobs.run(
                            "SHOW TRANSACTIONS YIELD status, metaData "
                            "WHERE status STARTS WITH 'Blocked' "
                            "  AND metaData.tkb_test_tx = $tag "
                            "RETURN status",
                            tag=tx_tag,
                        ).data()
                        if rows:
                            a_blocked = True
                            break
                        time.sleep(0.05)
                    assert a_blocked, "expected Neo4j server to report tx_a blocked on TKBSyncState lock"
                    tx_b.commit()
                    t_a.join(timeout=10)
                except Exception:
                    tx_b.rollback()
                    raise

            assert len(err_a) == 1 and "stale Neo4j sync snapshot" in str(err_a[0])
            with driver.session(database="neo4j") as session:
                assert sync_mod._read_current_epoch(session, state_uid) == base_epoch + 1
                assert (
                    session.run(
                        "MATCH (a:TKBAssertion {uid:$uid}) RETURN count(a) AS n",
                        uid=f"{namespace}:{revoked_id}",
                    ).single()["n"]
                    == 0
                )

            # Live external relationship coexistence + revoke/restore in-place regression:
            # 1) Attach an unmanaged same-type SUBJECT edge and an ExternalApp edge.
            with driver.session(database="neo4j") as session:
                session.run(
                    "MATCH (e:TKBEntity {uid:$euid}) "
                    "CREATE (ext:ExternalApp {uid:$xuid})-[:EXTERNAL_LINK {owner:'ext'}]->(e)",
                    euid=ext_entity_uid,
                    xuid=ext_node_uid,
                ).consume()
                session.run(
                    "MATCH (a:TKBAssertion {uid:$auid}), (s:TKBEntity {uid:$suid}) "
                    "CREATE (a)-[:SUBJECT {owner:'ext'}]->(s)",
                    auid=ext_assertion_uid,
                    suid=ext_assertion_sub_uid,
                ).consume()
            # Re-sync twice: managed edge coexists with unmanaged SUBJECT edge without duplicating.
            sync_neo4j(db, driver=driver, namespace=namespace)
            sync_neo4j(db, driver=driver, namespace=namespace)
            with driver.session(database="neo4j") as session:
                assert (
                    session.run(
                        "MATCH (:TKBAssertion {uid:$auid})-[r:SUBJECT]->(:TKBEntity {uid:$suid}) "
                        "RETURN count(r) AS n",
                        auid=ext_assertion_uid,
                        suid=ext_assertion_sub_uid,
                    ).single()["n"]
                    == 2
                )
            # 2) Revoke all assertions: owned edges are deleted, external edges survive, endpoints retire in-place.
            saved_doc = deepcopy(doc)
            doc.update(entities=[], assertions=[])
            save()
            ext_report = sync_neo4j(db, driver=driver, namespace=namespace)
            assert ext_report["detached_counts"]["entities"] >= 1
            with driver.session(database="neo4j") as session:
                assert (
                    session.run(
                        "MATCH (e:Entity {uid:$euid}) RETURN count(e) AS n",
                        euid=ext_entity_uid,
                    ).single()["n"]
                    == 0
                )
                assert (
                    session.run(
                        "MATCH (:ExternalApp {uid:$xuid})-[r:EXTERNAL_LINK {owner:'ext'}]->(e:TKBEntity:TKBDetached {uid:$euid}) "
                        "RETURN count(r) AS n",
                        xuid=ext_node_uid,
                        euid=ext_entity_uid,
                    ).single()["n"]
                    == 1
                )
                assert (
                    session.run(
                        "MATCH (:TKBAssertion:TKBDetached {uid:$auid})-[r:SUBJECT {owner:'ext'}]->(:TKBEntity:TKBDetached {uid:$suid}) "
                        "RETURN count(r) AS n",
                        auid=ext_assertion_uid,
                        suid=ext_assertion_sub_uid,
                    ).single()["n"]
                    == 1
                )
                assert (
                    session.run(
                        "MATCH ()-[r {tkb_managed:true, tkb_namespace:$ns}]-() RETURN count(r) AS n",
                        ns=namespace,
                    ).single()["n"]
                    == 0
                )
            # 3) Restore assertions: retired endpoint reactivates in-place (still 1 node with external edge attached).
            doc.update(saved_doc)
            save()
            sync_neo4j(db, driver=driver, namespace=namespace)
            with driver.session(database="neo4j") as session:
                assert (
                    session.run(
                        "MATCH (e:TKBEntity {uid:$euid}) RETURN count(e) AS n",
                        euid=ext_entity_uid,
                    ).single()["n"]
                    == 1
                )
                assert (
                    session.run(
                        "MATCH (:ExternalApp {uid:$xuid})-[:EXTERNAL_LINK {owner:'ext'}]->(e:Entity:TKBEntity {uid:$euid}) "
                        "WHERE e.tkb_active = true AND NOT e:TKBDetached RETURN count(e) AS n",
                        xuid=ext_node_uid,
                        euid=ext_entity_uid,
                    ).single()["n"]
                    == 1
                )
        finally:
            doc.update(entities=[], assertions=[])
            save()
            sync_neo4j(db, driver=driver, namespace=namespace)
            with driver.session(database="neo4j") as session:
                session.run(
                    "MATCH (n) WHERE n.uid IN [$suid, $xuid] OR (n:TKBDetached AND n.tkb_namespace=$ns) "
                    "DETACH DELETE n",
                    suid=state_uid,
                    xuid=ext_node_uid,
                    ns=namespace,
                ).consume()
