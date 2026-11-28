"""Stage 0 核心契约、SQLite 跨表复合外键/CHECK 门禁、五态视觉标签与只读路径保护测试."""

from __future__ import annotations

import csv
import sqlite3
import stat
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError
from typer.testing import CliRunner

from tensile_kb.cli import _probe_visual_csv_readonly, app
from tensile_kb.config import (
    assert_writable_db_path,
    find_project_root,
    load_external_sources,
)
from tensile_kb.db.connection import init_database, list_table_counts, sqlite_session
from tensile_kb.domain.enums import (
    AssertionKind,
    ChunkOriginType,
    DataModality,
    DatasetOrigin,
    FractureLocation,
    FractureMode,
    FractureState,
    HumanVerdict,
    KnowledgeSourceKind,
    NumericFieldStatus,
    ReviewStatus,
    StrainMethod,
    StressConvention,
    ValidityEntryKind,
    VisualObservationValue,
)
from tensile_kb.domain.models import (
    CurveRecordContract,
    DatasetContract,
    ExperimentRecordContract,
    KGAssertionContract,
    KnowledgeSourceContract,
    RetrievalChunkContract,
    ScalarBenchmarkContract,
    StandardSeedEntryContract,
    ValidityReviewContract,
    VisualSampleContract,
    normalize_visual_observation,
    parse_optional_visual_float,
    parse_optional_visual_int,
)

EXPECTED_TABLES = {
    "curve_records",
    "datasets",
    "eval_runs",
    "experiment_records",
    "ingest_batches",
    "kg_assertions",
    "kg_entities",
    "knowledge_sources",
    "retrieval_chunks",
    "scalar_benchmarks",
    "schema_migrations",
    "validity_reviews",
    "visual_samples",
}


def test_sqlite_cross_table_composite_fks_and_checks(tmp_path: Path) -> None:
    db_file = tmp_path / "test_kb.db"
    tables = init_database(db_file)
    assert set(tables) == EXPECTED_TABLES

    with sqlite_session(db_file) as conn:
        assert conn.execute("PRAGMA foreign_keys;").fetchone()[0] == 1

        # 注册视觉真实库、视觉合成库、公开曲线库、标量基准库
        conn.executescript(
            """
            INSERT INTO datasets (dataset_id, name, data_modality, origin) VALUES
                ('ds_vid_real', 'Real Videos', 'video_only', 'real_experiment'),
                ('ds_vid_syn', 'Synthetic Videos', 'video_only', 'synthetic_geometry'),
                ('ds_curve_pub', 'Public PEEK Curves', 'public_curve_only', 'public_dataset'),
                ('ds_scalar', 'Zenodo 188 Scalar', 'scalar_table', 'public_dataset');

            INSERT INTO ingest_batches (batch_id, dataset_id, importer_version, status) VALUES
                ('b_vid_real', 'ds_vid_real', '0.1.0', 'succeeded'),
                ('b_vid_syn', 'ds_vid_syn', '0.1.0', 'succeeded'),
                ('b_curve_pub', 'ds_curve_pub', '0.1.0', 'succeeded'),
                ('b_scalar', 'ds_scalar', '0.1.0', 'succeeded');

            INSERT INTO experiment_records
                (record_id, dataset_id, batch_id, source_record_id, data_modality, origin, material_class, strain_method)
            VALUES
                ('rec_vid_1', 'ds_vid_real', 'b_vid_real', 'video_0001', 'video_only', 'real_experiment', '金属', 'none'),
                ('rec_syn_1', 'ds_vid_syn', 'b_vid_syn', 'syn_0001', 'video_only', 'synthetic_geometry', '陶瓷', 'none'),
                ('rec_cur_1', 'ds_curve_pub', 'b_curve_pub', 'peek_01', 'public_curve_only', 'public_dataset', '高分子', 'dic_2d');
            """
        )

        # 1. ON DELETE RESTRICT 阻止删除已被批次引用的父数据集
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM datasets WHERE dataset_id = 'ds_vid_real';")

        # 2. scalar_table 数据集即使伪造行级模态也无法插入 experiment_records（复合外键拦截）
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO experiment_records
                (record_id, dataset_id, batch_id, source_record_id, data_modality, origin, material_class, strain_method)
                VALUES ('rec_bad_scalar', 'ds_scalar', 'b_scalar', 'row_1', 'public_curve_only', 'public_dataset', '高分子', 'dic_2d');
                """
            )

        # 3. 跨数据集错绑 batch_id 被复合外键拦截
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO experiment_records
                (record_id, dataset_id, batch_id, source_record_id, data_modality, origin, material_class, strain_method)
                VALUES ('rec_bad_batch', 'ds_vid_real', 'b_vid_syn', 'video_999', 'video_only', 'real_experiment', '金属', 'none');
                """
            )

        # 4. 禁止向 video_only 记录挂接 curve_records（零伪造配对门禁）
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                f"""
                INSERT INTO curve_records
                (curve_id, record_id, data_modality, source_file_rel, file_sha256, point_count, stress_convention, strain_method, extractor_version)
                VALUES ('c_bad', 'rec_vid_1', 'public_curve_only', 'x.xlsx', '{"a" * 64}', 100, 'engineering', 'dic_2d', '0.1.0');
                """
            )

        # 5. 禁止向 public_curve_only 记录挂接 visual_samples
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO visual_samples
                (record_id, data_modality, video_rel_path, annotation_status, fracture_state, fracture_mode, fracture_location,
                 anomaly_unclamped, anomaly_video, anomaly_explosive, phenom_elongation, phenom_necking, phenom_cracking, phenom_debonding, phenom_post_slip, raw_row_json)
                VALUES ('rec_cur_1', 'video_only', 'v.mp4', '已标注·无断裂', '未断裂', '无', '无',
                        '否', '否', '否', '否', '否', '否', '否', '否', '{}');
                """
            )

        # 6. 合法插入含 '无' 与 '未标注' 的视觉记录及公开曲线记录应通过
        conn.execute(
            """
            INSERT INTO visual_samples
            (record_id, data_modality, video_rel_path, annotation_status, fracture_state, fracture_mode, fracture_location,
             fracture_time_status, fracture_time_s, frame_before_status, frame_after_status,
             anomaly_unclamped, anomaly_video, anomaly_explosive, phenom_elongation, phenom_necking, phenom_cracking, phenom_debonding, phenom_post_slip, raw_row_json)
            VALUES ('rec_vid_1', 'video_only', 'data/videos/video_0002.mp4', '已标注·无断裂', '未断裂', '无', '无',
                    '无', NULL, '无', '无',
                    '否', '否', '无', '无法判断', '否', '未标注', '否', '否', '{"id":"video_0002"}');
            """
        )

        # 7. 标准源禁止全文切片，且图谱三元组强制精确对应来源类型并拒绝合成视频冒充实验观察
        conn.executescript(
            """
            INSERT INTO knowledge_sources (source_id, source_kind, title, standard_code, standard_version, fulltext_allowed)
            VALUES ('std_1', 'standard_summary', 'GB/T 228.1', 'GB/T 228.1', '2021', 0);

            INSERT INTO knowledge_sources (source_id, source_kind, title, doi, fulltext_allowed, license_note)
            VALUES ('oa_1', 'oa_paper', 'PEEK FFF Study', '10.3390/polym18060748', 1, 'test license');

            INSERT INTO kg_entities (entity_id, category, canonical_name) VALUES
                ('ent_grip', 'visual_phenomenon', '夹持根部断裂'),
                ('ent_flag', 'failure_criterion', '需人工复核抗拉强度有效性');
            """
        )

        # 标准源插入 parsed_text 检索块被拦截
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                f"""
                INSERT INTO retrieval_chunks
                (chunk_id, source_id, fulltext_allowed, chunk_index, origin_type, content, content_sha256, chunker_version)
                VALUES ('chk_bad', 'std_1', 0, 0, 'parsed_text', '违规全文切片', '{"b" * 64}', '0.1.0');
                """
            )

        # standard_rule 错误指向 oa_paper 被复合外键与 CHECK 拦截
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO kg_assertions
                (assertion_id, subject_id, predicate, object_id, assertion_kind, source_id, source_kind, evidence_locator, evidence_quote)
                VALUES ('as_bad_kind', 'ent_grip', 'TRIGGERS', 'ent_flag', 'standard_rule', 'oa_1', 'oa_paper', 'p.3', 'quote');
                """
            )

        # experimental_observation 错误指向 Blender 合成动画记录被拦截
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO kg_assertions
                (assertion_id, subject_id, predicate, object_id, assertion_kind, experiment_record_id, record_origin, evidence_locator, evidence_quote)
                VALUES ('as_bad_syn', 'ent_grip', 'OBSERVED_WITH', 'ent_flag', 'experimental_observation', 'rec_syn_1', 'synthetic_geometry', 'frame 550', 'synthetic');
                """
            )

        # 空空白串审核人被拦截
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO kg_assertions
                (assertion_id, subject_id, predicate, object_id, assertion_kind, source_id, source_kind, evidence_locator, evidence_quote, review_status, reviewer)
                VALUES ('as_bad_rev', 'ent_grip', 'TRIGGERS', 'ent_flag', 'standard_rule', 'std_1', 'standard_summary', '条款摘要', '过渡区断裂复核', 'human_approved', '   ');
                """
            )

        # 合法的已人工审核断言通过
        conn.execute(
            """
            INSERT INTO kg_assertions
            (assertion_id, subject_id, predicate, object_id, assertion_kind, source_id, source_kind, evidence_locator, evidence_quote, review_status, reviewer)
            VALUES ('as_ok', 'ent_grip', 'TRIGGERS', 'ent_flag', 'standard_rule', 'std_1', 'standard_summary', '条款摘要', '过渡区断裂复核', 'human_approved', 'liuyang');
            """
        )

        # NULL 主键在 SQLite 层被 NOT NULL 硬拦截（防止绕过 MATCH SIMPLE 复合外键）
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO visual_samples
                (record_id, data_modality, video_rel_path, annotation_status, fracture_state, fracture_mode, fracture_location,
                 anomaly_unclamped, anomaly_video, anomaly_explosive, phenom_elongation, phenom_necking, phenom_cracking, phenom_debonding, phenom_post_slip, raw_row_json)
                VALUES (NULL, 'video_only', 'a.mp4', '已完成', '未断裂', '无', '无', '否', '否', '否', '是', '否', '否', '否', '否', '{}');
                """
            )


def test_pydantic_contracts_cover_all_domain_invariants() -> None:
    # 1. Dataset 与 ExperimentRecord 模态边界 + 空白裁剪
    with pytest.raises(ValidationError):
        DatasetContract(
            dataset_id="   ",
            name="Bad",
            data_modality=DataModality.VIDEO_ONLY,
            origin=DatasetOrigin.REAL_EXPERIMENT,
        )

    with pytest.raises(ValidationError, match="scalar_table"):
        ExperimentRecordContract(
            record_id="r_bad",
            dataset_id="zenodo_16815549",
            batch_id="b_scalar",
            source_record_id="row_1",
            data_modality=DataModality.SCALAR_TABLE,
            origin=DatasetOrigin.PUBLIC_DATASET,
            material_class="高分子",
        )

    # 2. CurveRecord 力学语义（unknown/crosshead 斜率标记、dic_2d 反向保护、load_only 禁填 MPa、应变区间顺序）
    with pytest.raises(ValidationError, match="slope_is_apparent_crosshead"):
        CurveRecordContract(
            curve_id="c_unk",
            record_id="r_c1",
            source_file_rel="curve.xlsx",
            file_sha256="a" * 64,
            point_count=200,
            stress_convention=StressConvention.ENGINEERING,
            strain_method=StrainMethod.UNKNOWN,
            linear_slope_mpa=3100.0,
            extractor_version="0.1.0",
        )

    with pytest.raises(ValidationError, match="dic_2d"):
        CurveRecordContract(
            curve_id="c_dic",
            record_id="r_c2",
            source_file_rel="curve.xlsx",
            file_sha256="a" * 64,
            point_count=200,
            stress_convention=StressConvention.ENGINEERING,
            strain_method=StrainMethod.DIC_2D,
            slope_is_apparent_crosshead=True,
            linear_slope_mpa=3500.0,
            extractor_version="0.1.0",
        )

    with pytest.raises(ValidationError, match="load_only"):
        CurveRecordContract(
            curve_id="c_load",
            record_id="r_c3",
            source_file_rel="curve.xlsx",
            file_sha256="a" * 64,
            point_count=200,
            stress_convention=StressConvention.LOAD_ONLY,
            strain_method=StrainMethod.EXTENSOMETER,
            peak_stress_mpa=85.0,
            extractor_version="0.1.0",
        )

    with pytest.raises(ValidationError, match="slope_strain_range"):
        CurveRecordContract(
            curve_id="c_rng",
            record_id="r_c4",
            source_file_rel="curve.xlsx",
            file_sha256="a" * 64,
            point_count=200,
            stress_convention=StressConvention.ENGINEERING,
            strain_method=StrainMethod.DIC_2D,
            slope_strain_range=(0.0025, 0.0005),
            extractor_version="0.1.0",
        )

    # 3. ScalarBenchmark、ValidityReview、RetrievalChunk 与 KGAssertion 契约
    sb = ScalarBenchmarkContract(
        benchmark_id="sb_1",
        dataset_id="zenodo_16815549",
        batch_id="b1",
        source_row_id="1",
        material_class="高分子",
        raw_row={"uts_mpa": "88.5"},
        process_params={"nozzle_temp_c": 410},
        reported_metrics={"uts_mpa": 88.5},
        source_doi="10.5281/ZENODO.16815549",
    )
    assert sb.source_doi == "10.5281/zenodo.16815549"

    with pytest.raises(ValidationError, match="human_verdict"):
        ValidityReviewContract(
            review_id="v1",
            record_id="rec_1",
            entry_kind=ValidityEntryKind.AUTO_FLAG,
            flag_code="clamping_slip",
            human_verdict=HumanVerdict.INVALID,
            rationale="不应允许自动判废",
        )

    with pytest.raises(ValidationError, match="manual_summary"):
        RetrievalChunkContract(
            chunk_id="chk_1",
            source_id="std_1",
            fulltext_allowed=False,
            chunk_index=0,
            origin_type=ChunkOriginType.PARSED_TEXT,
            content="违规标准全文切片",
            content_sha256="c" * 64,
            chunker_version="0.1.0",
        )

    with pytest.raises(ValidationError, match="禁止绑定几何合成动画"):
        KGAssertionContract(
            assertion_id="a_syn",
            subject_id="e1",
            predicate="SHOWS",
            object_id="e2",
            assertion_kind=AssertionKind.EXPERIMENTAL_OBSERVATION,
            experiment_record_id="rec_syn_1",
            record_origin=DatasetOrigin.SYNTHETIC_GEOMETRY,
            evidence_locator="frame 100",
            evidence_quote="synthetic observation",
        )


def test_curve_contract_requires_fit_provenance():
    base = {
        "curve_id": "c",
        "record_id": "r",
        "source_file_rel": "x",
        "file_sha256": "a" * 64,
        "point_count": 2,
        "stress_convention": "engineering",
        "strain_method": "dic_2d",
        "extractor_version": "1",
    }
    curve = CurveRecordContract(**base)
    assert curve.rule_status == "extracted_descriptive" and curve.load_drop_count is None
    context = {
        "linear_r2": 0.9,
        "slope_strain_range": (0.0, 0.1),
        "slope_point_count": 2,
        "normalized_channels_path": "var/curve",
        "normalized_channels_sha256": "0" * 64,
    }
    assert CurveRecordContract(**base, **context, linear_slope_mpa=1).linear_slope_mpa == 1
    for key in context:
        with pytest.raises(ValidationError):
            CurveRecordContract(
                **base, **{k: v for k, v in context.items() if k != key}, linear_slope_mpa=1
            )
    for invalid in [
        {"normalized_channels_path": " "},
        {"normalized_channels_sha256": "z" * 64},
        {"max_drop_ratio": 0},
        {"max_drop_ratio": 0.1, "load_drop_count": 0},
    ]:
        with pytest.raises(ValidationError):
            CurveRecordContract(**base, **invalid)


def test_review_and_license_contracts():
    review = {"review_id": "1", "record_id": "r", "rationale": "inspect"}
    for invalid in [
        {"entry_kind": "auto_flag", "flag_code": "slip", "rule_version": " "},
        {
            "entry_kind": "human_verdict",
            "human_verdict": "valid",
            "reviewer": "a",
            "rule_version": "1",
        },
    ]:
        with pytest.raises(ValidationError):
            ValidityReviewContract(**review, **invalid)
    source = {"source_id": "s", "source_kind": "oa_paper", "doi": "doi", "title": "t"}
    for invalid in [
        {"review_status": "human_approved", "reviewer": "a", "reviewed_at": " "},
        {"fulltext_allowed": True, "license_note": " "},
        {"year": 24},
    ]:
        with pytest.raises(ValidationError):
            KnowledgeSourceContract(**source, **invalid)
    seed = {
        "source_id": "s",
        "standard_code": "code",
        "standard_version": "24",
        "title": "title",
        "material_class": "metal",
        "scope_summary": "scope",
        "validity_notes": "notes",
        "review_status": "human_approved",
    }
    with pytest.raises(ValidationError):
        StandardSeedEntryContract(**seed, year=2024)
    with pytest.raises(ValidationError):
        StandardSeedEntryContract(**seed, year=24, reviewer="r", reviewed_at="today")


def test_five_state_visual_labels_and_real_sibling_csv_compatibility() -> None:
    assert normalize_visual_observation("是") == VisualObservationValue.YES
    assert normalize_visual_observation("否") == VisualObservationValue.NO
    assert normalize_visual_observation("无") == VisualObservationValue.NONE
    assert normalize_visual_observation("无法判断") == VisualObservationValue.UNCERTAIN
    assert normalize_visual_observation("无法确定") == VisualObservationValue.UNCERTAIN
    assert normalize_visual_observation("") == VisualObservationValue.UNLABELED
    assert normalize_visual_observation("   ") == VisualObservationValue.UNLABELED
    assert normalize_visual_observation(None) == VisualObservationValue.UNLABELED

    assert parse_optional_visual_float("无") == (NumericFieldStatus.NONE, None)
    assert parse_optional_visual_float("") == (NumericFieldStatus.UNLABELED, None)
    assert parse_optional_visual_float("18.5") == (NumericFieldStatus.PRESENT, 18.5)
    assert parse_optional_visual_int("无") == (NumericFieldStatus.NONE, None)
    assert parse_optional_visual_int("550") == (NumericFieldStatus.PRESENT, 550)

    # 若本机相邻只读 CSV 在场，全量逐行只读验证 110 + 65 条均可通过 VisualSampleContract
    sources = load_external_sources()
    for key in ("real_visual_csv", "synthetic_visual_csv"):
        csv_path = sources[key]
        if not csv_path.is_file():
            continue
        with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
            for row in csv.DictReader(fh):
                t_status, t_val = parse_optional_visual_float(row.get("断裂时间点"))
                fb_status, fb_val = parse_optional_visual_int(row.get("断裂帧_前"))
                fa_status, fa_val = parse_optional_visual_int(row.get("断裂帧_后"))
                _, low_s = parse_optional_visual_float(row.get("断裂时间范围_下界"))
                _, high_s = parse_optional_visual_float(row.get("断裂时间范围_上界"))
                sample = VisualSampleContract(
                    record_id=f"{key}_{row['id']}",
                    video_rel_path=row["video_path"],
                    resolution=row.get("清晰度") or None,
                    duration_s=float(row["视频时长"]) if row.get("视频时长") else None,
                    fps=float(row["视频帧率"]) if row.get("视频帧率") else None,
                    total_frames=int(row["视频总帧数"]) if row.get("视频总帧数") else None,
                    annotation_status=row["标注状态"],
                    fracture_state=FractureState(
                        "无法判断" if row["断裂状态"] == "无法确定" else row["断裂状态"]
                    ),
                    fracture_mode=FractureMode(
                        "无法判断" if row["断裂模式"] in {"无法确定", "无法识别"} else row["断裂模式"]
                    ),
                    fracture_location=FractureLocation(
                        "无法判断" if row["断裂位置"] == "无法确定" else row["断裂位置"]
                    ),
                    fracture_time_status=t_status,
                    fracture_time_s=t_val,
                    frame_before_status=fb_status,
                    fracture_frame_before=fb_val,
                    frame_after_status=fa_status,
                    fracture_frame_after=fa_val,
                    time_bound_lower_s=low_s,
                    time_bound_upper_s=high_s,
                    anomaly_unclamped=normalize_visual_observation(row.get("异常_未夹紧")),
                    anomaly_video=normalize_visual_observation(row.get("异常_视频异常")),
                    anomaly_explosive=normalize_visual_observation(row.get("异常_爆炸性断裂")),
                    phenom_elongation=normalize_visual_observation(row.get("现象_伸长")),
                    phenom_necking=normalize_visual_observation(row.get("现象_颈缩")),
                    phenom_cracking=normalize_visual_observation(row.get("现象_开裂")),
                    phenom_debonding=normalize_visual_observation(row.get("现象_界面分离")),
                    phenom_post_slip=normalize_visual_observation(row.get("现象_断后脱夹")),
                    annotation_note=row.get("标注备注") or None,
                    raw_row=dict(row),
                )
                assert sample.record_id.startswith(key)


def test_standards_seed_yaml_full_contract_and_iso527_coverage() -> None:
    seed_path = find_project_root() / "data" / "standards" / "standards_seed.yaml"
    payload = yaml.safe_load(seed_path.read_text(encoding="utf-8"))
    standards = payload["standards"]
    assert [s['year'] for s in standards] == [2021, 2018, 2012, 2014, 2019, 2024, 2022, 2017, 2018]

    seen_ids: set[str] = set()
    codes: set[str] = set()
    for item in standards:
        entry = StandardSeedEntryContract(
            source_id=item["source_id"],
            standard_code=item["standard_code"],
            standard_version=str(item["standard_version"]),
            year=item['year'],
            title=item["title"],
            material_class=item["material_class"],
            review_status=ReviewStatus(item["review_status"]),
            scope_summary=item["scope_summary"],
            validity_notes=item["validity_notes"],
        )
        assert entry.source_id not in seen_ids
        seen_ids.add(entry.source_id)
        codes.add(entry.standard_code)

        ks = KnowledgeSourceContract(
            source_id=entry.source_id,
            source_kind=KnowledgeSourceKind.STANDARD_SUMMARY,
            title=entry.title,
            standard_code=entry.standard_code,
            standard_version=entry.standard_version,
            review_status=entry.review_status,
            fulltext_allowed=False,
        )
        assert ks.fulltext_allowed is False

    assert {"GB/T 228.1", "GB/T 3354", "ISO 527-2", "ASTM D638", "ASTM C1273"} <= codes


def test_cross_cwd_root_anchoring_write_guard_and_readonly_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    true_root = find_project_root()

    # 1. 即使切换 cwd 到外部陌生目录或相邻仓库父目录，find_project_root 仍精确锚定 tensile-kb
    external_dir = tmp_path / "other_project"
    external_dir.mkdir()
    (external_dir / "pyproject.toml").write_text(
        '[project]\nname = "some-other-repo"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    monkeypatch.chdir(external_dir)
    assert find_project_root() == true_root

    # 2. 尝试向相邻仓库或非授权外部路径写数据库被 PermissionError 拦截
    sibling_target = true_root.parent / "BlenderTensileVideo" / "pollute.db"
    with pytest.raises(PermissionError):
        assert_writable_db_path(sibling_target, true_root)
    with pytest.raises(PermissionError):
        init_database(sibling_target)

    # 3. UTF-8 BOM 只读 CSV 探针
    bom_csv = tmp_path / "bom_sample.csv"
    bom_csv.write_bytes("id,video_path,材料类型\r\nv1,a.mp4,金属\r\n".encode("utf-8-sig"))
    assert "首列='id'" in _probe_visual_csv_readonly(bom_csv)

    # 4. 缺失数据库时 schema-info / list_table_counts 零创建副作用
    missing_db = tmp_path / "never_created.db"
    assert list_table_counts(missing_db) == {}
    assert not missing_db.exists()

    # 5. 冻结只读目录 (0o555) + 只读数据库文件 (0o444) 上运行 schema-info 与 doctor 零写入且不生成 -wal
    ro_dir = tmp_path / "ro_check"
    ro_dir.mkdir()
    db_file = ro_dir / "readonly_kb.db"
    init_database(db_file)
    for suffix in ("-wal", "-shm"):
        aux = Path(f"{db_file}{suffix}")
        if aux.exists():
            aux.unlink()
    db_file.chmod(stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
    ro_dir.chmod(stat.S_IRUSR | stat.S_IXUSR | stat.S_IRGRP | stat.S_IXGRP)

    try:
        counts = list_table_counts(db_file)
        assert counts["schema_migrations"] == 1
        assert not Path(f"{db_file}-wal").exists()

        with sqlite_session(db_file, readonly=True) as ro_conn, pytest.raises(
            sqlite3.OperationalError
        ):
            ro_conn.execute(
                "INSERT INTO schema_migrations (version_id) VALUES ('illegal_write');"
            )

        runner = CliRunner()
        monkeypatch.setenv("TKB_DB_PATH", str(db_file))
        res_info = runner.invoke(app, ["schema-info"])
        assert res_info.exit_code == 0, res_info.output
        res_doc = runner.invoke(app, ["doctor", "--json"])
        assert res_doc.exit_code == 0, res_doc.output
        assert not Path(f"{db_file}-wal").exists()
    finally:
        ro_dir.chmod(stat.S_IRWXU)
        db_file.chmod(stat.S_IRUSR | stat.S_IWUSR)
