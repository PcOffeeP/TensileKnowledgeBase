import json
import os
import re
from pathlib import Path

import yaml

from tensile_kb.config import (
    assert_writable_artifact_path,
    assert_writable_db_path,
    find_project_root,
)
from tensile_kb.curves.channels import (
    normalize_channels,
    render_normalized_channels_bytes,
    write_normalized_channels_atomic,
)
from tensile_kb.curves.extract import (
    CURVE_RULE_VERSION,
    EXTRACTOR_VERSION,
    MANAGED_CURVE_RULE_VERSIONS,
    extract_curve_features,
)
from tensile_kb.datasets.config import CurveDatasetConfig
from tensile_kb.db.connection import init_database, sqlite_session
from tensile_kb.domain.models import (
    CurveRecordContract,
    ExperimentRecordContract,
    ValidityReviewContract,
)
from tensile_kb.ingest.dataset_batch import begin_batch, digest, persist
from tensile_kb.review import compute_experiment_evidence_sha256

CURVE_IMPORTER_VERSION = f"curve_ingest_v2:{EXTRACTOR_VERSION}:{CURVE_RULE_VERSION}"


def _snapshot(directory, pattern):
    files = {}
    for path in sorted(directory.glob(pattern)):
        if not path.resolve().is_relative_to(directory):
            raise ValueError("curve input escapes source directory")
        if path.is_file():
            rel = path.relative_to(directory)
            files[rel] = digest(path.read_bytes())
    if not files:
        # Empty snapshots fail closed and preserve existing DB records rather than wiping a dataset.
        raise ValueError("no matching curve files")
    return files


def _is_protected_record(conn, rid: str) -> bool:
    if (
        conn.execute(
            "SELECT 1 FROM validity_reviews "
            "WHERE record_id=? AND entry_kind='human_verdict' LIMIT 1",
            (rid,),
        ).fetchone()
        is not None
    ):
        return True
    return (
        conn.execute(
            "SELECT 1 FROM kg_assertions WHERE experiment_record_id=? LIMIT 1",
            (rid,),
        ).fetchone()
        is not None
    )


def _has_evidence_locked_kg_assertion(conn, rid: str) -> bool:
    """Return True if rid has any human_approved KG assertion binding experiment_evidence_sha256."""
    rows = conn.execute(
        "SELECT qualifiers_json FROM kg_assertions "
        "WHERE experiment_record_id=? AND review_status='human_approved'",
        (rid,),
    ).fetchall()
    for (raw_q,) in rows:
        try:
            q = json.loads(raw_q) if raw_q else {}
        except ValueError:
            continue
        if isinstance(q, dict) and q.get("experiment_evidence_sha256"):
            return True
    return False


def import_curves(
    db_path,
    config,
    input_dir,
    channels_dir=None,
    *,
    project_root=None,
    allow_reextract_approved_kg: bool = False,
):
    raw = config.read_bytes()
    cfg = CurveDatasetConfig.model_validate(yaml.safe_load(raw))
    root = (project_root or find_project_root()).resolve()
    directory = input_dir.resolve()
    output = assert_writable_artifact_path(
        channels_dir or root / "var" / "normalized_channels" / cfg.dataset_id,
        kind="normalized_channels",
        project_root=root,
    )
    db = assert_writable_db_path(db_path, project_root=root)
    if output.is_relative_to(directory) or db.is_relative_to(directory):
        raise ValueError("write targets must be outside the input directory")
    files = _snapshot(directory, cfg.file_glob)
    for rel in files:
        if any(part != part.strip() for part in rel.parts):
            raise ValueError(
                f"curve filename contains leading or trailing whitespace: {rel.as_posix()!r}"
            )
    current_rids = [f"{cfg.dataset_id}::{rel.as_posix()}" for rel in files]
    if len(set(current_rids)) != len(current_rids):
        raise ValueError("duplicate normalized curve record IDs in batch")
    config_hash = digest(raw)
    combined = digest(
        json.dumps([config_hash, [(p.as_posix(), h) for p, h in files.items()]]).encode()
    )
    init_database(db)
    created = []
    try:
        with sqlite_session(db) as conn:
            batch, noop = begin_batch(
                conn,
                cfg,
                cfg.data_modality,
                CURVE_IMPORTER_VERSION,
                directory,
                combined,
                config_hash,
                len(files),
            )
            if noop:
                placeholders = ",".join("?" for _ in current_rids)
                existing_artifacts = conn.execute(
                    f"SELECT c.normalized_channels_path, c.normalized_channels_sha256 "
                    f"FROM curve_records c WHERE c.record_id IN ({placeholders})",
                    current_rids,
                ).fetchall()

                def _artifact_valid(rel_path: str | None, expected_sha: str | None) -> bool:
                    if not rel_path or not expected_sha:
                        return False
                    for base in (root, db.parent):
                        candidate = base / rel_path
                        if candidate.is_file():
                            return digest(candidate.read_bytes()) == expected_sha
                    return False

                if len(existing_artifacts) == len(current_rids) and all(
                    _artifact_valid(r[0], r[1]) for r in existing_artifacts
                ):
                    return {
                        "batch_id": batch,
                        "dataset_id": cfg.dataset_id,
                        "skipped_noop": True,
                        "row_count": len(files),
                    }
                # Normalized artifacts were lost or corrupted on disk; force a clean rebuild batch.
                batch, _ = begin_batch(
                    conn,
                    cfg,
                    cfg.data_modality,
                    CURVE_IMPORTER_VERSION,
                    directory,
                    combined,
                    config_hash,
                    len(files),
                    force=True,
                )
            # Reconcile removed curve sources inside the same transaction:
            # fail-closed if any removed record has human verdicts or KG assertions.
            existing_rids = {
                r[0]
                for r in conn.execute(
                    "SELECT record_id FROM experiment_records WHERE dataset_id=?",
                    (cfg.dataset_id,),
                )
            }
            stale_rids = sorted(existing_rids - set(current_rids))
            if stale_rids:
                placeholders = ",".join("?" for _ in stale_rids)
                protected_human = {
                    r[0]
                    for r in conn.execute(
                        f"SELECT DISTINCT record_id FROM validity_reviews "
                        f"WHERE entry_kind='human_verdict' AND record_id IN ({placeholders})",
                        stale_rids,
                    )
                }
                protected_kg = {
                    r[0]
                    for r in conn.execute(
                        f"SELECT DISTINCT experiment_record_id FROM kg_assertions "
                        f"WHERE experiment_record_id IN ({placeholders})",
                        stale_rids,
                    )
                }
                protected = sorted(protected_human | protected_kg)
                if protected:
                    raise ValueError(
                        "Cannot remove curve sources with existing human verdicts or KG assertions: "
                        + ", ".join(protected)
                    )
                conn.execute(
                    f"DELETE FROM validity_reviews WHERE entry_kind='auto_flag' AND record_id IN ({placeholders})",
                    stale_rids,
                )
                conn.execute(
                    f"DELETE FROM experiment_records WHERE record_id IN ({placeholders})",
                    stale_rids,
                )
            conn.execute("PRAGMA defer_foreign_keys=ON")
            seen_targets: set[Path] = set()
            for rel, checksum in files.items():
                source_id = rel.as_posix()
                rid = f"{cfg.dataset_id}::{source_id}"
                old = conn.execute(
                    "SELECT source_file_rel, file_sha256, source_sheet, "
                    "stress_convention, strain_method, normalized_channels_sha256 "
                    "FROM curve_records WHERE record_id=?",
                    (rid,),
                ).fetchone()
                if old and old[0] != rel.as_posix():
                    raise ValueError("source file identity changed")
                protected = bool(old) and _is_protected_record(conn, rid)
                if protected and (
                    old[1] != checksum
                    or old[2] != cfg.sheet_name
                    or old[3] != cfg.stress_convention
                    or old[4] != cfg.strain_method
                ):
                    raise ValueError(
                        f"Cannot change source content, sheet, or mechanics metadata for protected curve {rid}"
                    )
                source = (directory / rel).resolve()
                if not source.is_relative_to(directory):
                    raise ValueError("curve input escapes source directory")
                data = source.read_bytes()
                if digest(data) != checksum:
                    raise ValueError("curve input changed during import")
                rows = normalize_channels(data, cfg)
                channel_payload = render_normalized_channels_bytes(rows)
                channel_hash = digest(channel_payload)
                if protected and old[5] != channel_hash:
                    raise ValueError(
                        f"Cannot change normalized curve channels for protected curve {rid} "
                        "(e.g. column mapping, units, or cross_section_area_mm2)"
                    )
                features, flags = extract_curve_features(
                    rows,
                    cfg,
                    source_file_rel=rel.as_posix(),
                    file_sha256=checksum,
                    source_sheet=cfg.sheet_name,
                )
                # Collision-free batch-scoped filename derived from full relative path + hash.
                safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", rel.name)
                rel_tag = digest(source_id.encode("utf-8"))[:12]
                target = output / batch / rel.parent / f"{safe_name}__{rel_tag}.csv"
                if target in seen_targets:
                    raise ValueError(f"normalized channel target collision: {target}")
                seen_targets.add(target)
                artifact, channel_hash = write_normalized_channels_atomic(
                    target, rows, project_root=root, payload=channel_payload
                )
                created.append(artifact)
                portable = (
                    artifact.relative_to(root)
                    if artifact.is_relative_to(root)
                    else Path(os.path.relpath(artifact, db.parent))
                )
                record = ExperimentRecordContract(
                    record_id=rid,
                    dataset_id=cfg.dataset_id,
                    batch_id=batch,
                    source_record_id=source_id,
                    data_modality=cfg.data_modality,
                    origin=cfg.origin,
                    material_class=cfg.material_class,
                    material_grade=cfg.material_grade,
                    standard_code=cfg.standard_code,
                    strain_method=cfg.strain_method,
                    auto_review_status="review_required" if flags else "pass_preliminary",
                )
                curve = CurveRecordContract(
                    curve_id=f"curve::{rid}",
                    record_id=rid,
                    source_file_rel=rel.as_posix(),
                    source_sheet=cfg.sheet_name,
                    file_sha256=checksum,
                    point_count=len(rows),
                    stress_convention=cfg.stress_convention,
                    strain_method=cfg.strain_method,
                    normalized_channels_path=portable.as_posix(),
                    normalized_channels_sha256=channel_hash,
                    extractor_version=EXTRACTOR_VERSION,
                    rule_status=cfg.rule_status,
                    **features,
                )
                old_evidence_sha = (
                    compute_experiment_evidence_sha256(conn, rid)
                    if old and _has_evidence_locked_kg_assertion(conn, rid)
                    else None
                )
                persist(conn, "experiment_records", ["record_id"], record, ["raw_metadata"])
                persist(
                    conn,
                    "curve_records",
                    ["curve_id"],
                    curve,
                    ["feature_params", "slope_strain_range"],
                )
                rule_placeholders = ",".join("?" for _ in MANAGED_CURVE_RULE_VERSIONS)
                conn.execute(
                    f"DELETE FROM validity_reviews WHERE record_id=? AND entry_kind='auto_flag' "
                    f"AND rule_version IN ({rule_placeholders})",
                    (rid, *MANAGED_CURVE_RULE_VERSIONS),
                )
                for code in flags:
                    review = ValidityReviewContract(
                        review_id=f"auto::{rid}::{code}::{CURVE_RULE_VERSION}",
                        record_id=rid,
                        entry_kind="auto_flag",
                        rule_version=CURVE_RULE_VERSION,
                        flag_code=code,
                        rationale=f"Descriptive curve check: {code}",
                        evidence=features,
                    )
                    persist(conn, "validity_reviews", ["review_id"], review, ["evidence"])
                # 根据清理并重建后的全部现存自动标旗决定 auto_review_status，避免保留的独立标旗被移出复核队列。
                has_any_auto_flag = (
                    conn.execute(
                        "SELECT 1 FROM validity_reviews "
                        "WHERE record_id=? AND entry_kind='auto_flag' LIMIT 1",
                        (rid,),
                    ).fetchone()
                    is not None
                )
                desired_status = "review_required" if has_any_auto_flag else "pass_preliminary"
                if record.auto_review_status != desired_status:
                    conn.execute(
                        "UPDATE experiment_records SET auto_review_status=? WHERE record_id=?",
                        (desired_status, rid),
                    )
                # 对绑定了证据哈希的已审批 KG 断言，默认禁止静默重算导致断言被同步流程撤下；
                # 需用户显式传 allow_reextract_approved_kg=True 并在升级后重新复审签发人工结论与图谱快照。
                if old_evidence_sha is not None and not allow_reextract_approved_kg:
                    new_evidence_sha = compute_experiment_evidence_sha256(conn, rid)
                    if new_evidence_sha != old_evidence_sha:
                        raise ValueError(
                            f"Cannot silently re-extract curve {rid} with evidence-locked "
                            f"human_approved KG assertions (evidence sha changed from "
                            f"{old_evidence_sha[:12]} to {(new_evidence_sha or 'none')[:12]}); "
                            "re-run with --allow-reextract-approved-kg and re-review/re-approve "
                            "human verdict and KG snapshot"
                        )
    except BaseException:
        for artifact in created:
            artifact.unlink(missing_ok=True)
        for artifact in created:
            parent = artifact.parent
            while parent != output and parent.is_relative_to(output):
                try:
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent
        raise
    return {
        "batch_id": batch,
        "dataset_id": cfg.dataset_id,
        "skipped_noop": False,
        "row_count": len(files),
    }
