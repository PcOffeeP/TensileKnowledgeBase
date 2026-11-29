import json
import os
from collections import Counter
from pathlib import Path

import yaml

from tensile_kb.config import (
    assert_writable_artifact_path,
    assert_writable_db_path,
    find_project_root,
)
from tensile_kb.curves.channels import normalize_channels, write_normalized_channels_atomic
from tensile_kb.curves.extract import CURVE_RULE_VERSION, EXTRACTOR_VERSION, extract_curve_features
from tensile_kb.datasets.config import CurveDatasetConfig
from tensile_kb.db.connection import init_database, sqlite_session
from tensile_kb.domain.models import (
    CurveRecordContract,
    ExperimentRecordContract,
    ValidityReviewContract,
)
from tensile_kb.ingest.dataset_batch import begin_batch, digest, persist

CURVE_IMPORTER_VERSION = "curve_ingest_v1"


def _snapshot(directory, pattern):
    files = {}
    for path in sorted(directory.glob(pattern)):
        if not path.resolve().is_relative_to(directory):
            raise ValueError("curve input escapes source directory")
        if path.is_file():
            rel = path.relative_to(directory)
            files[rel] = digest(path.read_bytes())
    if not files:
        raise ValueError("no matching curve files")
    return files


def import_curves(db_path, config, input_dir, channels_dir=None, *, project_root=None):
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
    stems = Counter(p.with_suffix("") for p in files)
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
                return {
                    "batch_id": batch,
                    "dataset_id": cfg.dataset_id,
                    "skipped_noop": True,
                    "row_count": len(files),
                }
            conn.execute("PRAGMA defer_foreign_keys=ON")
            for rel, checksum in files.items():
                stem = rel.with_suffix("")
                source_id = (
                    stem if stems[stem] == 1 and len(rel.suffixes) <= 1 else rel
                ).as_posix()
                rid = f"{cfg.dataset_id}::{source_id}"
                old = conn.execute(
                    "SELECT source_file_rel FROM curve_records WHERE record_id=?", (rid,)
                ).fetchone()
                if old and old[0] != rel.as_posix():
                    raise ValueError("source file identity changed")
                source = (directory / rel).resolve()
                if not source.is_relative_to(directory):
                    raise ValueError("curve input escapes source directory")
                data = source.read_bytes()
                if digest(data) != checksum:
                    raise ValueError("curve input changed during import")
                rows = normalize_channels(data, cfg)
                features, flags = extract_curve_features(rows, cfg)
                # Batch-specific paths never overwrite the last committed snapshot on rollback.
                target = (
                    output
                    / batch
                    / rel.parent
                    / (rel.stem + ".csv" if stems[stem] == 1 else rel.name + ".csv")
                )
                artifact, channel_hash = write_normalized_channels_atomic(
                    target, rows, project_root=root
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
                persist(conn, "experiment_records", ["record_id"], record, ["raw_metadata"])
                persist(
                    conn,
                    "curve_records",
                    ["curve_id"],
                    curve,
                    ["feature_params", "slope_strain_range"],
                )
                conn.execute(
                    "DELETE FROM validity_reviews WHERE record_id=? AND entry_kind='auto_flag' AND rule_version=?",
                    (rid, CURVE_RULE_VERSION),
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
