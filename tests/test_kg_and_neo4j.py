import json
import re
import sys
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
from tensile_kb.kg.neo4j_sync import sync_neo4j
from tensile_kb.kg.schema import KGSnapshotContract
from tensile_kb.kg.store import expand_kg, fetch_approved_kg_snapshot, import_kg_snapshot
from tensile_kb.knowledge.sources import ingest_standards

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


class FakeDriver:
    """Interpret the small managed Cypher subset; keep actual UID nodes and directed edges."""

    def __init__(self):
        self.nodes = {}
        self.edges = set()
        self.constraints = set()
        self.in_tx = False

    def session(self, *, database):
        return nullcontext(self)

    def execute_write(self, callback, *args):
        self.in_tx = True
        try:
            return callback(self, *args)
        finally:
            self.in_tx = False

    def run(self, statement, **params):
        q = " ".join(statement.split())
        count = 0
        if not self.in_tx:
            m = re.fullmatch(
                r"CREATE CONSTRAINT (\w+) IF NOT EXISTS FOR \(n:(TKB\w+)\) REQUIRE n.uid IS UNIQUE",
                q,
            )
            assert m, q
            self.constraints.add(m[2])
        elif "SET n = row" in q:
            label = re.search(r"MERGE \(n:(\w+) \{uid: row.uid\}", q)[1]
            assert label in self.constraints
            for row in params["rows"]:
                self.nodes[label, row["uid"]] = row.copy()
        elif "DELETE r" in q:
            rel = re.search(r"\[r:(\w+)\]", q)[1]
            assert "old.uid <> row.target" in q and "row.target IS NULL" in q
            for row in params["rows"]:
                self.edges -= {
                    e for e in self.edges if e[:2] == (row["uid"], rel) and e[2][1] != row["target"]
                }
        elif "MERGE (a)-[:" in q:
            rel = re.search(r"MERGE \(a\)-\[:(\w+)\]->\(n\)", q)[1]
            label = re.search(r"\(n:(\w+) \{uid:row.target\}", q)[1]
            for row in params["rows"]:
                key = label, row["target"]
                if key in self.nodes and ("TKBAssertion", row["uid"]) in self.nodes:
                    self.edges.add((row["uid"], rel, key))
        else:
            m = re.fullmatch(
                r"MATCH \(n:(\w+) \{tkb_namespace:\$namespace\}\) WHERE NOT n.uid IN \$uids DETACH DELETE n",
                q,
            )
            assert m, q
            for key, node in self.nodes.copy().items():
                if (
                    key[0] == m[1]
                    and node["tkb_namespace"] == params["namespace"]
                    and key[1] not in params["uids"]
                ):
                    del self.nodes[key]
                    count += 1
                    self.edges -= {
                        e for e in self.edges if e[2] == key or ("TKBAssertion", e[0]) == key
                    }
        return SimpleNamespace(
            consume=lambda: SimpleNamespace(counters=SimpleNamespace(nodes_deleted=count))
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
    a.update(
        subject_id=b["subject_id"],
        predicate=b["predicate"],
        object_id=b["object_id"],
        source_id="std_astm_e8_e8m",
    )
    save()
    sync()
    outgoing = {
        (rel, key[1]) for uid, rel, key in driver.edges if uid == "local:" + a["assertion_id"]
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


@pytest.mark.parametrize("origin", ["real_experiment", "public_dataset"])
def test_observation_and_literature(graph, origin):
    db, doc, save = graph
    modality = "video_only" if origin == "real_experiment" else "public_curve_only"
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
            "INSERT INTO knowledge_sources(source_id,source_kind,title,doi,review_status,reviewer,reviewed_at) VALUES('paper','oa_paper','fixture','10.1234/fixture','human_approved','fixture','2025-01-01')"
        )
        c.execute(
            "INSERT INTO retrieval_chunks(chunk_id,source_id,chunk_index,origin_type,content,content_sha256,chunker_version) VALUES('chunk','paper',0,'manual_summary','fixture',?,'test')",
            ("0" * 64,),
        )
    obs, claim = doc["assertions"][:2]
    doc["assertions"] = [obs, claim]
    obs.update(
        assertion_kind="experimental_observation",
        source_kind=None,
        source_id=None,
        experiment_record_id="r",
        record_origin=origin,
    )
    claim.update(
        assertion_kind="literature_claim",
        source_kind="oa_paper",
        source_id="paper",
        qualifiers={"chunk_id": "chunk"},
    )
    save()
    answer = expand_kg(db, obs["object_id"])
    assert answer["clue_source_ids"] == ["paper"] and answer["clue_dois"] == ["10.1234/fixture"]
    assert answer["assertions"][0]["experiment_record"]["origin"] == origin
    assert answer["assertions"][0]["experiment_record"]["data_modality"] == modality
    driver = FakeDriver()
    sync_neo4j(db, driver=driver)
    assert any(edge[1] == "OBSERVED_IN" for edge in driver.edges)
    obs["review_status"] = "rejected"
    doc["assertions"].remove(claim)
    save()
    assert sync_neo4j(db, driver=driver)["pruned_counts"]["experiment_records"] == 1
    assert not driver.nodes and not driver.edges


@pytest.mark.neo4j
def test_live_projection(graph):
    import os

    if not os.getenv("TKB_TEST_NEO4J"):
        pytest.skip("set TKB_TEST_NEO4J to enable live integration")
    neo = pytest.importorskip("neo4j")
    db, doc, save = graph
    save()
    namespace = "test_" + uuid4().hex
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
        finally:
            doc.update(entities=[], assertions=[])
            save()
            sync_neo4j(db, driver=driver, namespace=namespace)
