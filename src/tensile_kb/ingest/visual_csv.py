"""Validate complete visual source snapshots before opening the write transaction."""

import csv
import hashlib
import io
import json
from collections import Counter
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from uuid import uuid4

from pydantic import ConfigDict

from tensile_kb.audit import _has_private_path
from tensile_kb.config import load_external_sources
from tensile_kb.db.connection import init_database, sqlite_session
from tensile_kb.domain.enums import DatasetOrigin
from tensile_kb.domain.enums import VisualAutoFlagCode as Flag
from tensile_kb.domain.models import (
    DatasetContract,
    ExperimentRecordContract,
    ValidityReviewContract,
    VisualSampleContract,
    normalize_visual_observation,
    parse_optional_visual_float,
    parse_optional_visual_int,
)

IMPORTER_VERSION = "visual_csv_v1"
VISUAL_RULE_VERSION = "visual_rules_v1"
REAL_VISUAL_DATASET_ID = "ds_visual_real_v1"
SYNTHETIC_VISUAL_DATASET_ID = "ds_visual_synthetic_video_v1"
REQUIRED_VISUAL_COLUMNS = (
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
)
OBSERVATIONS = {
    "anomaly_unclamped": "异常_未夹紧",
    "anomaly_video": "异常_视频异常",
    "anomaly_explosive": "异常_爆炸性断裂",
    "phenom_elongation": "现象_伸长",
    "phenom_necking": "现象_颈缩",
    "phenom_cracking": "现象_开裂",
    "phenom_debonding": "现象_界面分离",
    "phenom_post_slip": "现象_断后脱夹",
}
RULES = (
    ("anomaly_unclamped", "是", Flag.CLAMPING_SLIP),
    ("fracture_location", "夹持根部", Flag.GRIP_REGION_FAILURE),
    ("anomaly_video", "是", Flag.VIDEO_QUALITY_ANOMALY),
    ("fracture_location", "标距外非根部", Flag.OUT_OF_GAUGE_FRACTURE),
    ("anomaly_explosive", "是", Flag.EXPLOSIVE_FRACTURE),
    ("annotation_status", "无法判读", Flag.UNREADABLE_ANNOTATION),
)


class _VisualRecord(ExperimentRecordContract):
    # All identifiers are generated or trimmed before validation. Material labels
    # are source data and must retain even their original whitespace.
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False, allow_inf_nan=False)


@dataclass
class Batch:
    dataset: DatasetContract
    batch_id: str
    rows: list[tuple[ExperimentRecordContract, VisualSampleContract, list[ValidityReviewContract]]]


def _check_manifest(path, digest, header, ids, rows):
    if path is None:
        raise ValueError("Synthetic visual CSV requires a manifest")
    try:
        root = json.loads(path.read_text(encoding="utf-8"))
        data = root["validation_dataset"]
        items = root["items"]
        labels, members, directory = data["labels"], data["member_ids"], data["video_directory"]
        if (
            not isinstance(items, list)
            or len(items) != len(ids)
            or any(
                not isinstance(it, dict)
                or not isinstance(it.get("id"), str)
                or not isinstance(it.get("video_path"), str)
                for it in items
            )
        ):
            raise ValueError("Synthetic manifest items do not match CSV")
        item_paths = {it["id"]: it["video_path"].strip() for it in items}
        if (
            labels["sha256"] != digest
            or type(labels["row_count"]) is not int
            or labels["row_count"] != len(rows)
            or labels["columns"] != header
            or not isinstance(members, list)
            or len(members) != len(ids)
            or set(members) != set(ids)
            or len(item_paths) != len(ids)
            or set(item_paths) != set(ids)
            or not isinstance(directory, str)
            or not directory.strip()
            or any(
                row["video_path"].strip() != f"{directory.rstrip('/')}/{key}.mp4"
                or item_paths[key] != row["video_path"].strip()
                for key, row in zip(ids, rows, strict=True)
            )
        ):
            raise ValueError("Synthetic manifest does not match CSV")
    except (TypeError, KeyError) as exc:
        raise ValueError("Malformed synthetic manifest") from exc


def _parse_row(dataset, batch_id, key, raw):
    record_id = f"{dataset.dataset_id}::{key}"

    def label(column):
        value = raw[column].strip()
        return "无法判断" if value in {"无法确定", "无法识别"} else value or "未标注"

    time_status, time = parse_optional_visual_float(raw["断裂时间点"])
    before_status, before = parse_optional_visual_int(raw["断裂帧_前"])
    after_status, after = parse_optional_visual_int(raw["断裂帧_后"])
    path = raw["video_path"].strip()
    if Path(path).is_absolute() or PureWindowsPath(path).drive:
        raise ValueError("Expected relative video path")
    sample = VisualSampleContract(
        record_id=record_id,
        video_rel_path=path,
        resolution=raw["清晰度"].strip() or None,
        duration_s=raw["视频时长"].strip() or None,
        fps=raw["视频帧率"].strip() or None,
        total_frames=raw["视频总帧数"].strip() or None,
        annotation_status=raw["标注状态"],
        fracture_state=label("断裂状态"),
        fracture_location=label("断裂位置"),
        fracture_mode=label("断裂模式"),
        fracture_time_status=time_status,
        fracture_time_s=time,
        frame_before_status=before_status,
        fracture_frame_before=before,
        frame_after_status=after_status,
        fracture_frame_after=after,
        time_bound_lower_s=parse_optional_visual_float(raw["断裂时间范围_下界"])[1],
        time_bound_upper_s=parse_optional_visual_float(raw["断裂时间范围_上界"])[1],
        annotation_note=raw["标注备注"].strip() or None,
        raw_row=raw,
        **{
            field: normalize_visual_observation(raw[column])
            for field, column in OBSERVATIONS.items()
        },
    )
    flags = [
        ValidityReviewContract(
            review_id=f"auto::{record_id}::{code}::{VISUAL_RULE_VERSION}",
            record_id=record_id,
            entry_kind="auto_flag",
            rule_version=VISUAL_RULE_VERSION,
            flag_code=code,
            rationale=f"{field} = {value}",
            evidence={field: value},
        )
        for field, value, code in RULES
        if getattr(sample, field) == value
    ]
    material = raw["材料类型"]
    metadata = {"source_material_class": material}
    if (
        dataset.origin == DatasetOrigin.SYNTHETIC_GEOMETRY
        and material == "其他(无机非)"
        and "项目确认材料为陶瓷" in raw["标注备注"]
    ):
        material = "陶瓷"
        metadata["material_class_mapping_rule"] = "synthetic_manifest_confirmed_ceramic"
    if not material.strip():
        raise ValueError("Blank material class")
    record = _VisualRecord(
        record_id=record_id,
        dataset_id=dataset.dataset_id,
        batch_id=batch_id,
        source_record_id=key,
        data_modality=dataset.data_modality,
        origin=dataset.origin,
        material_class=material,
        raw_metadata=metadata,
        auto_review_status="review_required" if flags else "pass_preliminary",
    )
    return record, sample, flags


def _matches_synthetic_manifest(manifest_path: Path, digest: str) -> bool:
    if not manifest_path.is_file():
        return False
    try:
        root = json.loads(manifest_path.read_text(encoding="utf-8"))
        return (
            isinstance(root, dict)
            and root.get("validation_dataset", {}).get("labels", {}).get("sha256") == digest
        )
    except (OSError, ValueError, AttributeError):
        return False


def _guard_source_origin_crossover(
    path: Path, digest: str, *, synthetic: bool, manifest_path: Path | None = None
) -> None:
    resolved = path.expanduser().resolve()
    known = load_external_sources()
    if not synthetic:
        if resolved == known["synthetic_visual_csv"].resolve():
            raise ValueError("Refusing to ingest configured synthetic visual CSV as real_experiment")
        candidates = [
            resolved.parent / "manifest.json",
            known["synthetic_manifest_json"].resolve(),
        ]
        if manifest_path is not None:
            candidates.append(manifest_path.expanduser().resolve())
        for candidate_manifest in candidates:
            if _matches_synthetic_manifest(candidate_manifest, digest):
                raise ValueError(
                    "Refusing to ingest a synthetic visual dataset matching manifest.json as real_experiment"
                )
    elif resolved == known["real_visual_csv"].resolve():
        raise ValueError("Refusing to ingest configured real visual CSV as synthetic_geometry")


def _prepare(path, synthetic, manifest_path):
    # Hash and parse the same bytes, even if a producer replaces the source file.
    resolved_path = path.expanduser().resolve()
    snapshot = resolved_path.read_bytes()
    digest = hashlib.sha256(snapshot).hexdigest()
    _guard_source_origin_crossover(
        resolved_path, digest, synthetic=synthetic, manifest_path=manifest_path
    )
    with io.TextIOWrapper(io.BytesIO(snapshot), encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        header = reader.fieldnames or []
        if len(set(header)) != len(header) or not set(REQUIRED_VISUAL_COLUMNS) <= set(header):
            raise ValueError("Duplicate or missing visual CSV columns")
        rows = list(reader)
    if any(None in row or None in row.values() for row in rows):
        raise ValueError("Invalid row width")
    if _has_private_path(rows):
        raise ValueError("Visual source contains a private host path")
    ids = [row["id"].strip() for row in rows]
    if "" in ids or len(set(ids)) != len(ids):
        raise ValueError("Missing or duplicate visual record ID")
    if synthetic:
        _check_manifest(manifest_path, digest, header, ids, rows)
    name = "synthetic_visual_csv" if synthetic else "real_visual_csv"
    source_path_sha256 = hashlib.sha256(str(resolved_path).encode("utf-8")).hexdigest()
    dataset = DatasetContract(
        dataset_id=SYNTHETIC_VISUAL_DATASET_ID if synthetic else REAL_VISUAL_DATASET_ID,
        origin=DatasetOrigin.SYNTHETIC_GEOMETRY if synthetic else DatasetOrigin.REAL_EXPERIMENT,
        data_modality="video_only",
        name=name,
        source_uri=f"external://{name}",
        source_sha256=digest,
        metadata={"source_path_sha256": source_path_sha256},
    )
    batch_id = uuid4().hex
    return Batch(
        dataset,
        batch_id,
        [_parse_row(dataset, batch_id, key, row) for key, row in zip(ids, rows, strict=True)],
    )


def _store_model(conn, table, model, conflict):
    # Column names come exclusively from contract fields, never CSV headers.
    values = model.model_dump(mode="json")
    for key in ("raw_row", "raw_metadata", "evidence", "metadata"):
        if key in values:
            values[key + "_json"] = json.dumps(values.pop(key), ensure_ascii=False)
    conn.execute(
        f"INSERT INTO {table} ({','.join(values)}) VALUES ({','.join('?' for _ in values)}) ON CONFLICT {conflict}",
        tuple(values.values()),
    )


def _store_batch(conn, batch):
    ds = batch.dataset
    key = (ds.dataset_id, IMPORTER_VERSION, ds.source_sha256)
    identity = conn.execute(
        "SELECT data_modality, origin, metadata_json FROM datasets WHERE dataset_id=?",
        (ds.dataset_id,),
    ).fetchone()
    if identity:
        if (identity[0], identity[1]) != (ds.data_modality, ds.origin):
            raise ValueError("Existing dataset identity mismatch")
        existing_meta = json.loads(identity[2]) if identity[2] else {}
        existing_path_sha = existing_meta.get("source_path_sha256")
        incoming_path_sha = ds.metadata.get("source_path_sha256")
        if not existing_path_sha or existing_path_sha != incoming_path_sha:
            raise ValueError(
                f"Source path mismatch for existing dataset {ds.dataset_id}: "
                "refusing to overwrite records from an unbound or different source CSV"
            )
    latest = conn.execute(
        "SELECT batch_id, importer_version, source_sha256 FROM ingest_batches "
        "WHERE dataset_id=? AND status='succeeded' ORDER BY rowid DESC LIMIT 1",
        (ds.dataset_id,),
    ).fetchone()
    if latest and (latest[1], latest[2]) == (IMPORTER_VERSION, ds.source_sha256):
        return {"dataset_id": ds.dataset_id, "batch_id": latest[0], "skipped_noop": True}
    _store_model(
        conn,
        "datasets",
        ds,
        "(dataset_id) DO UPDATE SET name=excluded.name,source_uri=excluded.source_uri,source_sha256=excluded.source_sha256,metadata_json=excluded.metadata_json",
    )
    conn.execute(
        "INSERT INTO ingest_batches(batch_id,dataset_id,importer_version,source_sha256,status) VALUES(?,?,?,?,'running')",
        (batch.batch_id, *key),
    )
    materials, states, codes = Counter(), Counter(), Counter()
    flagged = 0
    for record, sample, flags in batch.rows:
        existing_video = conn.execute(
            "SELECT video_rel_path FROM visual_samples WHERE record_id=?",
            (record.record_id,),
        ).fetchone()
        if existing_video and existing_video[0] != sample.video_rel_path:
            raise ValueError(
                f"Sample identity conflict for {record.record_id}: "
                f"existing video_rel_path={existing_video[0]!r} != {sample.video_rel_path!r}"
            )
        _store_model(
            conn,
            "experiment_records",
            record,
            "(record_id) DO UPDATE SET batch_id=excluded.batch_id,material_class=excluded.material_class,auto_review_status=excluded.auto_review_status,raw_metadata_json=excluded.raw_metadata_json",
        )
        columns = [
            "raw_row_json" if k == "raw_row" else k
            for k in VisualSampleContract.model_fields
            if k not in {"record_id", "data_modality", "video_rel_path"}
        ]
        _store_model(
            conn,
            "visual_samples",
            sample,
            "(record_id) DO UPDATE SET " + ",".join(f"{k}=excluded.{k}" for k in columns),
        )
        for flag in flags:
            _store_model(
                conn,
                "validity_reviews",
                flag,
                "(record_id,flag_code,rule_version) WHERE entry_kind='auto_flag' DO UPDATE SET rationale=excluded.rationale,evidence_json=excluded.evidence_json",
            )
        active = [flag.flag_code for flag in flags]
        delete = "DELETE FROM validity_reviews WHERE record_id=? AND entry_kind='auto_flag' AND rule_version=?"
        if active:
            delete += f" AND flag_code NOT IN ({','.join('?' for _ in active)})"
        conn.execute(delete, (record.record_id, VISUAL_RULE_VERSION, *active))
        materials[record.material_class] += 1
        states.update(getattr(sample, k) for k in OBSERVATIONS)
        codes.update(active)
        flagged += bool(active)
    stats = {
        "material_classes": materials,
        "five_state_counts": states,
        "auto_flag_counts": codes,
        "flagged_record_count": flagged,
    }
    conn.execute(
        "UPDATE ingest_batches SET status='succeeded',row_count=?,error_count=0,finished_at=strftime('%Y-%m-%dT%H:%M:%SZ','now'),stats_json=? WHERE batch_id=?",
        (len(batch.rows), json.dumps(stats, ensure_ascii=False), batch.batch_id),
    )
    return {
        "dataset_id": ds.dataset_id,
        "batch_id": batch.batch_id,
        "row_count": len(batch.rows),
        "stats": stats,
        "skipped_noop": False,
    }


def import_visual_csv(
    db_path: Path,
    *,
    real_csv: Path | None = None,
    synthetic_csv: Path | None = None,
    manifest_path: Path | None = None,
) -> list[dict]:
    if (
        real_csv is not None
        and synthetic_csv is not None
        and real_csv.expanduser().resolve() == synthetic_csv.expanduser().resolve()
    ):
        raise ValueError("Refusing to ingest the same visual CSV as both real and synthetic")
    batches = []
    if real_csv is not None:
        batches.append(_prepare(real_csv, False, manifest_path))
    if synthetic_csv is not None:
        batches.append(_prepare(synthetic_csv, True, manifest_path))
    if not batches:
        raise ValueError("No visual CSV source selected")
    if len(batches) == 2 and batches[0].dataset.source_sha256 == batches[1].dataset.source_sha256:
        raise ValueError("Refusing to ingest identical CSV content as both real and synthetic")
    init_database(db_path)
    with sqlite_session(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        return [_store_batch(conn, batch) for batch in batches]
