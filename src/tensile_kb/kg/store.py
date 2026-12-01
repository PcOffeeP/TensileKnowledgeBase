"""Atomic snapshot reconciliation and the canonical approved projection."""

import json
from collections import Counter
from pathlib import Path
from uuid import uuid4

import yaml

from tensile_kb.db.connection import init_database, sqlite_session
from tensile_kb.domain.enums import AssertionKind, EntityCategory
from tensile_kb.kg.schema import KGSnapshotContract, normalized


def _check_evidence(conn, a):
    if a.experiment_record_id:
        row = conn.execute(
            "SELECT 1 FROM experiment_records WHERE record_id=? AND origin=?",
            (a.experiment_record_id, a.record_origin),
        ).fetchone()
        if not row:
            raise ValueError(f"{a.assertion_id}: missing matching experiment")
        return
    source = conn.execute(
        """SELECT * FROM knowledge_sources WHERE source_id=? AND source_kind=?
        AND (source_kind!='standard_summary' OR fulltext_allowed=0)""",
        (a.source_id, a.source_kind),
    ).fetchone()
    approved = a.review_status == "human_approved"
    if not source or (approved and source["review_status"] != "human_approved"):
        raise ValueError(f"{a.assertion_id}: missing or ineligible source {a.source_id}")
    chunk = a.qualifiers.chunk_id
    if (approved or chunk is not None) and not conn.execute(
        """SELECT 1 FROM retrieval_chunks WHERE source_id=? AND fulltext_allowed=?
            AND (fulltext_allowed=1 OR origin_type='manual_summary') AND (? IS NULL OR chunk_id=?) LIMIT 1""",
        (a.source_id, source["fulltext_allowed"], chunk, chunk),
    ).fetchone():
        raise ValueError(f"{a.assertion_id}: missing compliant retrieval chunk")


def _upsert(conn, table, key, values, json_fields):
    for name in json_fields:
        values[name + "_json"] = json.dumps(values.pop(name), ensure_ascii=False, sort_keys=True)
    columns = [k for k in values if k != key]
    assignments = [f"{k}=excluded.{k}" for k in columns]
    if table == "kg_assertions":
        assignments.append("updated_at=strftime('%Y-%m-%dT%H:%M:%SZ', 'now')")
    conn.execute(
        f"INSERT INTO {table} ({','.join(values)}) VALUES ({','.join(':' + k for k in values)}) "
        f"ON CONFLICT({key}) DO UPDATE SET {','.join(assignments)} WHERE "
        + " OR ".join(f"{k} IS NOT excluded.{k}" for k in columns),
        values,
    )


def import_kg_snapshot(db_path, file_path) -> dict:
    snapshot = KGSnapshotContract.model_validate(yaml.safe_load(Path(file_path).read_text("utf-8")))
    init_database(db_path)
    with sqlite_session(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        desired = {(e.category, e.canonical_name): e.entity_id for e in snapshot.entities}
        # Release only conflicting natural keys; keep referenced primary keys in place.
        for eid, category, name in conn.execute(
            "SELECT entity_id,category,canonical_name FROM kg_entities"
        ).fetchall():
            if desired.get((category, name), eid) != eid:
                conn.execute(
                    "UPDATE kg_entities SET canonical_name=? WHERE entity_id=?", (uuid4().hex, eid)
                )
        for e in snapshot.entities:
            _upsert(conn, "kg_entities", "entity_id", e.model_dump(), ("aliases", "properties"))
        for a in snapshot.assertions:
            _check_evidence(conn, a)
            row = a.model_dump()
            row["qualifiers"] = a.qualifiers.model_dump(exclude_none=True)
            _upsert(conn, "kg_assertions", "assertion_id", row, ("qualifiers",))
        removed = {}
        for table, key, ids in [
            ("kg_assertions", "assertion_id", [a.assertion_id for a in snapshot.assertions]),
            ("kg_entities", "entity_id", list(desired.values())),
        ]:
            removed[table] = conn.execute(
                f"DELETE FROM {table} WHERE {key} NOT IN (SELECT value FROM json_each(?))",
                (json.dumps(ids),),
            ).rowcount
    counts = Counter(a.review_status for a in snapshot.assertions)
    return {
        "entities_total": len(desired),
        "entities_removed": removed["kg_entities"],
        "assertions_total": len(snapshot.assertions),
        "assertions_approved": counts["human_approved"],
        "assertions_draft": counts["draft_unverified"],
        "assertions_rejected": counts["rejected"],
        "assertions_removed": removed["kg_assertions"],
    }


def _entity_sql(alias):
    return f"""json_object('entity_id',{alias}.entity_id,'category',{alias}.category,'canonical_name',{alias}.canonical_name,
        'aliases',json({alias}.aliases_json),'properties',json({alias}.properties_json))"""


_APPROVED = f"""SELECT a.*, {_entity_sql("sub")} AS subject, {_entity_sql("obj")} AS object,
    json_object('source_id',s.source_id,'source_kind',s.source_kind,'standard_code',s.standard_code,
        'standard_version',s.standard_version,'doi',s.doi,'year',s.year,'title',s.title,'review_status',s.review_status) AS source,
    json_object('record_id',r.record_id,'dataset_id',r.dataset_id,'data_modality',r.data_modality,'origin',r.origin,
        'material_class',r.material_class,'material_grade',r.material_grade,'standard_code',r.standard_code,'strain_method',r.strain_method) AS experiment_record
    FROM kg_assertions a JOIN kg_entities sub ON sub.entity_id=a.subject_id JOIN kg_entities obj ON obj.entity_id=a.object_id
    LEFT JOIN knowledge_sources s ON s.source_id=a.source_id AND s.source_kind=a.source_kind AND s.review_status='human_approved'
        AND (s.source_kind!='standard_summary' OR s.fulltext_allowed=0)
    LEFT JOIN experiment_records r ON r.record_id=a.experiment_record_id AND r.origin=a.record_origin
        AND r.origin IN ('real_experiment','public_dataset')
    WHERE a.review_status='human_approved' AND trim(coalesce(a.reviewer,''))!='' AND (
        (a.assertion_kind IN ('standard_rule','literature_claim') AND s.source_id IS NOT NULL AND EXISTS
          (SELECT 1 FROM retrieval_chunks c WHERE c.source_id=s.source_id AND c.fulltext_allowed=s.fulltext_allowed
           AND (c.fulltext_allowed=1 OR c.origin_type='manual_summary') AND
           (json_extract(a.qualifiers_json,'$.chunk_id') IS NULL OR c.chunk_id=json_extract(a.qualifiers_json,'$.chunk_id'))))
        OR (a.assertion_kind='experimental_observation' AND r.record_id IS NOT NULL)) ORDER BY a.assertion_id"""


def fetch_approved_kg_snapshot(conn) -> dict:
    groups = {k: {} for k in ("entities", "sources", "experiment_records")}
    assertions = []
    cursor = conn.execute(_APPROVED)
    columns = [col[0] for col in cursor.description]
    for row in cursor:
        a = dict(zip(columns, row))
        for field, group, key in [
            ("subject", "entities", "entity_id"),
            ("object", "entities", "entity_id"),
            ("source", "sources", "source_id"),
            ("experiment_record", "experiment_records", "record_id"),
        ]:
            item = json.loads(a.pop(field))
            if item[key] is not None:
                groups[group][item[key]] = item
        a["qualifiers"] = json.loads(a.pop("qualifiers_json"))
        assertions.append(a)
    return {
        "assertions": assertions,
        **{k: [items[i] for i in sorted(items)] for k, items in groups.items()},
    }


def expand_kg(
    db_path, query, *, category=None, assertion_kind=None, direction="both", limit=50
) -> dict:
    term = normalized(query)
    if not term or direction not in {"both", "incoming", "outgoing"} or limit < 1:
        raise ValueError("invalid query, direction or limit")
    if category is not None:
        category = EntityCategory(category)
    if assertion_kind is not None:
        assertion_kind = AssertionKind(assertion_kind)
    with sqlite_session(db_path, readonly=True) as conn:
        snap = fetch_approved_kg_snapshot(conn)
    entities = {e["entity_id"]: e for e in snap["entities"]}
    sources = {s["source_id"]: s for s in snap["sources"]}
    records = {r["record_id"]: r for r in snap["experiment_records"]}
    exact, partial = [], []
    for e in entities.values():
        if category and e["category"] != category:
            continue
        names = [normalized(n) for n in (e["canonical_name"], *e["aliases"])]
        if term in names or term == normalized(e["entity_id"]):
            exact.append(e)
        elif any(term in n for n in names):
            partial.append(e)
    matches = exact or partial
    ids = {e["entity_id"] for e in matches}
    assertions, neighbors = [], set()
    clues = {k: set() for k in ("source_id", "standard_code", "doi")}
    for a in snap["assertions"]:
        sub, obj = a["subject_id"], a["object_id"]
        outgoing = sub in ids and direction != "incoming"
        incoming = obj in ids and direction != "outgoing"
        if not (incoming or outgoing) or (assertion_kind and a["assertion_kind"] != assertion_kind):
            continue
        if outgoing:
            neighbors.add(obj)
        if incoming:
            neighbors.add(sub)
        metadata = (
            {"source": sources[a["source_id"]]}
            if a["source_id"]
            else {"experiment_record": records[a["experiment_record_id"]]}
        )
        evidence = next(iter(metadata.values()))
        for key, values in clues.items():
            if value := evidence.get(key):
                values.add(value)
        assertions.append(
            dict(
                a,
                subject=entities[sub],
                object=entities[obj],
                **metadata,
                direction="both"
                if incoming and outgoing
                else "incoming"
                if incoming
                else "outgoing",
            )
        )
        if len(assertions) == limit:
            break
    return dict(
        backend="sqlite",
        query=query,
        matched_entities=matches,
        assertions=assertions,
        neighbor_entities=[entities[i] for i in sorted(neighbors)],
        **{f"clue_{k}s": sorted(v) for k, v in clues.items()},
    )
