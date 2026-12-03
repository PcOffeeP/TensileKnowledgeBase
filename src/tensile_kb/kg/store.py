"""Atomic snapshot reconciliation and the canonical approved projection."""

import json
import re
from collections import Counter
from pathlib import Path
from uuid import uuid4

import yaml

from tensile_kb.db.connection import init_database, sqlite_session
from tensile_kb.domain.enums import AssertionKind, EntityCategory
from tensile_kb.kg.schema import KGSnapshotContract, normalized
from tensile_kb.review import compute_experiment_evidence_sha256


class _UniqueKeySafeLoader(yaml.SafeLoader):
    """Reject duplicate YAML mapping keys before full-snapshot reconciliation."""


def _construct_unique_mapping(
    loader: yaml.SafeLoader, node: yaml.MappingNode, deep: bool = False
) -> dict:
    mapping = {}
    for key_node, value_node in node.value:
        if key_node.tag == "tag:yaml.org,2002:merge":
            raise ValueError("YAML merge key ('<<') is not supported in KG snapshots")
        key = loader.construct_object(key_node, deep=deep)
        try:
            seen = key in mapping
        except TypeError as exc:
            raise ValueError(f"unhashable YAML mapping key: {key!r}") from exc
        if seen:
            raise ValueError(f"duplicate YAML mapping key: {key!r}")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueKeySafeLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_unique_mapping,
)


def _load_yaml_unique_keys(text: str):
    return yaml.load(text, Loader=_UniqueKeySafeLoader)


def _normalize_ws(value: str) -> str:
    return " ".join(value.split())


def _find_supporting_chunks(
    conn,
    *,
    source_id: str,
    source_kind: str,
    fulltext_allowed: int,
    evidence_locator: str,
    evidence_quote: str,
    chunk_id: str | None,
) -> list[tuple[str, str]]:
    """Return compliant (chunk_id, content_sha256) pairs whose text actually carries evidence_quote."""
    quote_norm = _normalize_ws(evidence_quote)
    if not quote_norm:
        return []
    rows = conn.execute(
        """SELECT chunk_id, section_path, content, content_sha256
           FROM retrieval_chunks
           WHERE source_id=? AND fulltext_allowed=?
             AND (fulltext_allowed=1 OR origin_type='manual_summary')
             AND (? IS NULL OR chunk_id=?)
           ORDER BY chunk_id""",
        (source_id, fulltext_allowed, chunk_id, chunk_id),
    ).fetchall()
    require_section = (
        evidence_locator
        if source_kind == "standard_summary"
        and evidence_locator in {"scope_summary", "validity_notes"}
        else None
    )
    matched: list[tuple[str, str]] = []
    for row in rows:
        if require_section is not None and row["section_path"] != require_section:
            continue
        if quote_norm in _normalize_ws(row["content"]):
            matched.append((row["chunk_id"], row["content_sha256"]))
    return matched


def _check_evidence(conn, a) -> None:
    approved = a.review_status == "human_approved"
    if a.experiment_record_id:
        row = conn.execute(
            "SELECT 1 FROM experiment_records WHERE record_id=? AND origin=?",
            (a.experiment_record_id, a.record_origin),
        ).fetchone()
        if not row:
            raise ValueError(f"{a.assertion_id}: missing matching experiment")
        current_sha = compute_experiment_evidence_sha256(conn, a.experiment_record_id)
        if (
            a.qualifiers.experiment_evidence_sha256 is not None
            and a.qualifiers.experiment_evidence_sha256 != current_sha
        ):
            raise ValueError(
                f"{a.assertion_id}: experiment_evidence_sha256 does not match current record"
            )
        if approved:
            if a.qualifiers.experiment_evidence_sha256 != current_sha:
                raise ValueError(
                    f"{a.assertion_id}: human_approved experimental_observation requires matching "
                    "qualifiers.experiment_evidence_sha256"
                )
            latest_review = conn.execute(
                """SELECT evidence_json FROM validity_reviews
                   WHERE record_id=? AND entry_kind='human_verdict'
                     AND trim(coalesce(reviewer, '')) != ''
                   ORDER BY rowid DESC LIMIT 1""",
                (a.experiment_record_id,),
            ).fetchone()
            if not latest_review:
                raise ValueError(
                    f"{a.assertion_id}: experiment record {a.experiment_record_id} lacks human review"
                )
            review_ev = json.loads(latest_review["evidence_json"])
            if review_ev.get("record_evidence_sha256") != current_sha:
                raise ValueError(
                    f"{a.assertion_id}: experiment record {a.experiment_record_id} human review is stale "
                    "for current record contents"
                )
        return
    source = conn.execute(
        """SELECT * FROM knowledge_sources WHERE source_id=? AND source_kind=?
        AND (source_kind!='standard_summary' OR fulltext_allowed=0)""",
        (a.source_id, a.source_kind),
    ).fetchone()
    if not source or (approved and source["review_status"] != "human_approved"):
        raise ValueError(f"{a.assertion_id}: missing or ineligible source {a.source_id}")
    chunk = a.qualifiers.chunk_id
    if (approved or chunk is not None) and not _find_supporting_chunks(
        conn,
        source_id=a.source_id,
        source_kind=a.source_kind,
        fulltext_allowed=source["fulltext_allowed"],
        evidence_locator=a.evidence_locator,
        evidence_quote=a.evidence_quote,
        chunk_id=chunk,
    ):
        raise ValueError(f"{a.assertion_id}: missing supporting retrieval chunk for evidence quote")


def _upsert(conn, table, key, values, json_fields):
    for name in json_fields:
        values[name + "_json"] = json.dumps(
            values.pop(name), ensure_ascii=False, sort_keys=True, allow_nan=False
        )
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
    raw = _load_yaml_unique_keys(Path(file_path).read_text("utf-8"))
    snapshot = KGSnapshotContract.model_validate(raw)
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
            _upsert(
                conn,
                "kg_entities",
                "entity_id",
                e.model_dump(mode="json"),
                ("aliases", "properties"),
            )
        for a in snapshot.assertions:
            _check_evidence(conn, a)
            row = a.model_dump(mode="json")
            row["qualifiers"] = a.qualifiers.model_dump(mode="json", exclude_none=True)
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
    s.fulltext_allowed AS _source_fulltext_allowed,
    h.evidence_json AS _review_evidence_json,
    json_object('source_id',s.source_id,'source_kind',s.source_kind,'standard_code',s.standard_code,
        'standard_version',s.standard_version,'doi',s.doi,'year',s.year,'title',s.title,'review_status',s.review_status) AS source,
    json_object('record_id',r.record_id,'dataset_id',r.dataset_id,'data_modality',r.data_modality,'origin',r.origin,
        'material_class',r.material_class,'material_grade',r.material_grade,'standard_code',r.standard_code,
        'strain_method',r.strain_method,'effective_human_verdict',h.human_verdict,'effective_reviewer',h.reviewer) AS experiment_record
    FROM kg_assertions a JOIN kg_entities sub ON sub.entity_id=a.subject_id JOIN kg_entities obj ON obj.entity_id=a.object_id
    LEFT JOIN knowledge_sources s ON s.source_id=a.source_id AND s.source_kind=a.source_kind AND s.review_status='human_approved'
        AND (s.source_kind!='standard_summary' OR s.fulltext_allowed=0)
    LEFT JOIN experiment_records r ON r.record_id=a.experiment_record_id AND r.origin=a.record_origin
        AND r.origin IN ('real_experiment','public_dataset')
    LEFT JOIN validity_reviews h ON h.rowid = (
        SELECT vr.rowid FROM validity_reviews vr
        WHERE vr.record_id=r.record_id AND vr.entry_kind='human_verdict' AND trim(coalesce(vr.reviewer,''))!=''
        ORDER BY vr.rowid DESC LIMIT 1
    )
    WHERE a.review_status='human_approved' AND trim(coalesce(a.reviewer,''))!='' AND (
        (a.assertion_kind IN ('standard_rule','literature_claim') AND s.source_id IS NOT NULL)
        OR (a.assertion_kind='experimental_observation' AND r.record_id IS NOT NULL AND h.review_id IS NOT NULL)
    ) ORDER BY a.assertion_id"""


def fetch_approved_kg_snapshot(conn) -> dict:
    groups = {k: {} for k in ("entities", "sources", "experiment_records")}
    assertions = []
    started_tx = not conn.in_transaction
    if started_tx:
        conn.execute("BEGIN")
    try:
        cursor = conn.execute(_APPROVED)
        columns = [col[0] for col in cursor.description]
        rows = cursor.fetchall()
        for row in rows:
            a = dict(zip(columns, row))
            source_fulltext = a.pop("_source_fulltext_allowed")
            review_evidence_raw = a.pop("_review_evidence_json")
            qualifiers = json.loads(a.pop("qualifiers_json"))
            a["qualifiers"] = qualifiers
            if a["assertion_kind"] in {"standard_rule", "literature_claim"}:
                supporting = _find_supporting_chunks(
                    conn,
                    source_id=a["source_id"],
                    source_kind=a["source_kind"],
                    fulltext_allowed=source_fulltext,
                    evidence_locator=a["evidence_locator"],
                    evidence_quote=a["evidence_quote"],
                    chunk_id=qualifiers.get("chunk_id"),
                )
                if not supporting:
                    continue
                a["evidence_chunk_ids"] = [cid for cid, _ in supporting]
                a["evidence_chunk_sha256s"] = [sha for _, sha in supporting]
            else:
                current_sha = compute_experiment_evidence_sha256(conn, a["experiment_record_id"])
                review_ev = json.loads(review_evidence_raw) if review_evidence_raw else {}
                if (
                    not current_sha
                    or review_ev.get("record_evidence_sha256") != current_sha
                    or qualifiers.get("experiment_evidence_sha256") != current_sha
                ):
                    continue
                a["evidence_chunk_ids"] = []
                a["evidence_chunk_sha256s"] = []
            for field, group, key in [
                ("subject", "entities", "entity_id"),
                ("object", "entities", "entity_id"),
                ("source", "sources", "source_id"),
                ("experiment_record", "experiment_records", "record_id"),
            ]:
                item = json.loads(a.pop(field))
                if item[key] is not None:
                    groups[group][item[key]] = item
            assertions.append(a)
    finally:
        if started_tx and conn.in_transaction:
            conn.rollback()
    return {
        "assertions": assertions,
        **{k: [items[i] for i in sorted(items)] for k, items in groups.items()},
    }


def _contains_name(term, name):
    if len(name) < 2:
        return False
    ascii_alnum = "[a-zA-Z0-9]"
    left = f"(?<!{ascii_alnum})" if re.match(ascii_alnum, name[0]) else ""
    right = f"(?!{ascii_alnum})" if re.match(ascii_alnum, name[-1]) else ""
    return re.search(left + re.escape(name) + right, term) is not None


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
    return _expand_snapshot(snap, query, term, category, assertion_kind, direction, limit)


def _expand_snapshot(snap, query, term, category, assertion_kind, direction, limit, *, natural=False):
    entities = {e["entity_id"]: e for e in snap["entities"]}
    sources = {s["source_id"]: s for s in snap["sources"]}
    records = {r["record_id"]: r for r in snap["experiment_records"]}
    exact, partial = [], []
    for e in entities.values():
        if category and e["category"] != category:
            continue
        names = [normalized(n) for n in (e["canonical_name"], *e["aliases"])]
        entity_id = normalized(e["entity_id"])
        if natural:
            names.append(entity_id)
        if term in names or term == entity_id:
            exact.append(e)
        elif (
            any(_contains_name(term, n) for n in names)
            if natural
            else any(term in n for n in names)
        ):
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
