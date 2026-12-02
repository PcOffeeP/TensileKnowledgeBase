"""Read-only review queues and explicit, append-only human decisions."""

import hashlib
import json
from pathlib import Path
from typing import Any

from tensile_kb.audit import _has_private_path
from tensile_kb.db.connection import sqlite_session
from tensile_kb.domain.enums import AutoReviewStatus, HumanVerdict, ValidityEntryKind
from tensile_kb.domain.models import ValidityReviewContract


def compute_experiment_evidence_sha256(conn, record_id: str) -> str | None:
    """Compute a deterministic content fingerprint for an experiment record and its modal payload.

    Excludes batch_id and created_at so re-importing an unchanged row alongside edits to other rows
    in the same file preserves its evidence fingerprint, while any content change invalidates it.
    """
    rec = conn.execute(
        """SELECT record_id, dataset_id, source_record_id, data_modality, origin,
                  material_class, material_grade, standard_code, strain_method,
                  auto_review_status, raw_metadata_json
           FROM experiment_records WHERE record_id=?""",
        (record_id,),
    ).fetchone()
    if rec is None:
        return None
    vis = conn.execute(
        "SELECT * FROM visual_samples WHERE record_id=?", (record_id,)
    ).fetchone()
    # Select stable mechanical evidence fields only; exclude storage path normalized_channels_path
    # so rebuilding identical normalized channels into a new batch path preserves the fingerprint.
    crv = conn.execute(
        """SELECT curve_id, record_id, data_modality, source_file_rel, source_sheet,
                  file_sha256, point_count, stress_convention, strain_method,
                  slope_is_apparent_crosshead, normalized_channels_sha256, slope_point_count,
                  linear_slope_mpa, linear_r2, slope_strain_range_json, peak_stress_mpa,
                  strain_at_peak, load_drop_count, max_drop_ratio, extractor_version,
                  feature_params_json, rule_status
           FROM curve_records WHERE record_id=?""",
        (record_id,),
    ).fetchone()
    payload = {
        "experiment_record": dict(rec),
        "visual_sample": dict(vis) if vis is not None else None,
        "curve_record": dict(crv) if crv is not None else None,
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def list_review_records(
    db_path: Path,
    *,
    status="review_required",
    pending_human=False,
    include_synthetic=False,
    material_class=None,
    limit=None,
):
    conditions = []
    params = []
    if status != "all":
        conditions.append("e.auto_review_status=?")
        params.append(AutoReviewStatus(status))
    if not include_synthetic:
        conditions.append("e.origin IN ('real_experiment','public_dataset')")
    if pending_human:
        conditions.append("h.review_id IS NULL")
    if material_class is not None:
        conditions.append("e.material_class=?")
        params.append(material_class)
    sql = """SELECT e.*,h.human_verdict AS effective_human_verdict,h.reviewer AS effective_reviewer,
        h.created_at AS effective_reviewed_at,
        (SELECT count(*) FROM validity_reviews WHERE record_id=e.record_id AND entry_kind='human_verdict') AS human_verdict_count,
        (SELECT json_group_array(flag_code) FROM (SELECT flag_code FROM validity_reviews WHERE record_id=e.record_id AND entry_kind='auto_flag' ORDER BY flag_code,rule_version)) AS auto_flags
        FROM experiment_records e LEFT JOIN validity_reviews h ON h.rowid=(SELECT rowid FROM validity_reviews
        WHERE record_id=e.record_id AND entry_kind='human_verdict' ORDER BY rowid DESC LIMIT 1)"""
    if conditions:
        sql += " WHERE " + " AND ".join(conditions)
    sql += " ORDER BY e.record_id"
    if limit is not None:
        if limit < 0:
            raise ValueError("Negative review limit")
        sql += " LIMIT ?"
        params.append(limit)
    with sqlite_session(db_path, readonly=True) as conn:
        records = [dict(row) for row in conn.execute(sql, params)]
    for r in records:
        r["auto_flags"] = json.loads(r["auto_flags"])
    synthetic = sum(r["origin"] == "synthetic_geometry" for r in records)
    return {
        "records": records,
        "real_public_count": len(records) - synthetic,
        "synthetic_count": synthetic,
    }


def show_review_record(db_path: Path, record_id: str):
    with sqlite_session(db_path, readonly=True) as conn:
        conn.execute("BEGIN")
        record = conn.execute(
            "SELECT * FROM experiment_records WHERE record_id=?", (record_id,)
        ).fetchone()
        if not record:
            raise KeyError(record_id)
        sample = conn.execute(
            "SELECT * FROM visual_samples WHERE record_id=?", (record_id,)
        ).fetchone()
        reviews = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM validity_reviews WHERE record_id=? ORDER BY rowid ASC",
                (record_id,),
            )
        ]
    human = [r for r in reviews if r["entry_kind"] == "human_verdict"]
    return {
        "record": dict(record),
        "visual_sample": dict(sample) if sample else None,
        "auto_flags": [r for r in reviews if r["entry_kind"] == "auto_flag"],
        "human_verdicts": human,
        "effective_human_verdict": human[-1]["human_verdict"] if human else None,
    }


def record_human_verdict(
    db_path: Path,
    *,
    record_id: str,
    verdict: HumanVerdict,
    reviewer: str,
    rationale: str,
    evidence: dict[str, Any] | None = None,
):
    with sqlite_session(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        record = conn.execute(
            "SELECT origin FROM experiment_records WHERE record_id=?", (record_id,)
        ).fetchone()
        if not record:
            raise KeyError(record_id)
        if record[0] == "synthetic_geometry":
            raise ValueError("Synthetic animations have no experimental mechanical validity")
        prefix = f"human::{record_id}::"
        existing_ids = [
            row[0]
            for row in conn.execute(
                "SELECT review_id FROM validity_reviews WHERE record_id=? AND entry_kind='human_verdict'",
                (record_id,),
            )
        ]
        max_seq = len(existing_ids)
        for rid in existing_ids:
            if isinstance(rid, str) and rid.startswith(prefix):
                tail = rid.removeprefix(prefix)
                if tail.isdigit():
                    max_seq = max(max_seq, int(tail))
        seq = max_seq + 1
        evidence_payload = {} if evidence is None else dict(evidence)
        current_sha = compute_experiment_evidence_sha256(conn, record_id)
        if (
            "record_evidence_sha256" in evidence_payload
            and evidence_payload["record_evidence_sha256"] != current_sha
        ):
            raise ValueError("record_evidence_sha256 does not match current experiment record")
        evidence_payload["record_evidence_sha256"] = current_sha
        review = ValidityReviewContract(
            review_id=f"human::{record_id}::{seq:04d}",
            record_id=record_id,
            entry_kind=ValidityEntryKind.HUMAN_VERDICT,
            rule_version=None,
            human_verdict=verdict,
            reviewer=reviewer,
            rationale=rationale,
            evidence=evidence_payload,
        )
        values = review.model_dump(mode="json")
        if _has_private_path(values):
            raise ValueError("Review contains a private host path")
        values["evidence_json"] = json.dumps(values.pop("evidence"), ensure_ascii=False)
        conn.execute(
            "INSERT INTO validity_reviews(review_id,record_id,entry_kind,human_verdict,reviewer,rationale,evidence_json) VALUES(:review_id,:record_id,:entry_kind,:human_verdict,:reviewer,:rationale,:evidence_json)",
            values,
        )
        return values
