"""Pydantic v2 领域契约，在进入 SQLite 前强制校验模态隔离、版权边界、五态标签与复核分流."""

from __future__ import annotations

import math
import re
from pathlib import PureWindowsPath
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from tensile_kb.domain.enums import (
    AssertionKind,
    AutoReviewStatus,
    ChunkOriginType,
    CurveRuleStatus,
    DataModality,
    DatasetOrigin,
    EntityCategory,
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
from tensile_kb.domain.mechanics import (
    validate_curve_feature_params_toughness,
    validate_scalar_metrics,
)

SHA256_HEX_PATTERN = r"^[0-9a-f]{64}$"
_HEX64_RE = re.compile(SHA256_HEX_PATTERN)


class ContractBase(BaseModel):
    """所有领域契约的统一基类：禁止额外未声明字段、禁用非有限浮点并自动裁剪首尾空白."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)


def normalize_visual_observation(raw: str | None) -> VisualObservationValue:
    """将 28 列视觉标注表中的异常/现象单元格无损归一化为五态枚举."""
    if raw is None or not raw.strip():
        return VisualObservationValue.UNLABELED
    cleaned = raw.strip()
    if cleaned in {"无法判断", "无法确定", "无法识别"}:
        return VisualObservationValue.UNCERTAIN
    if cleaned == "是":
        return VisualObservationValue.YES
    if cleaned == "否":
        return VisualObservationValue.NO
    if cleaned == "无":
        return VisualObservationValue.NONE
    raise ValueError(f"未识别的视觉观察取值: {raw!r}")


def parse_optional_visual_float(raw: str | None) -> tuple[NumericFieldStatus, float | None]:
    """解析 28 列视觉标注表中的数值列（如断裂时间点），严格区分数值、'无' 与空白."""
    if raw is None or not raw.strip():
        return (NumericFieldStatus.UNLABELED, None)
    cleaned = raw.strip()
    if cleaned == "无":
        return (NumericFieldStatus.NONE, None)
    val = float(cleaned)
    if not math.isfinite(val):
        raise ValueError(f"非有限浮点取值不被允许: {raw!r}")
    return (NumericFieldStatus.PRESENT, val)


def parse_optional_visual_int(raw: str | None) -> tuple[NumericFieldStatus, int | None]:
    """解析 28 列视觉标注表中的整数帧号列，严格区分非负整数帧号、'无' 与空白."""
    if raw is None or not raw.strip():
        return (NumericFieldStatus.UNLABELED, None)
    cleaned = raw.strip()
    if cleaned == "无":
        return (NumericFieldStatus.NONE, None)
    val = int(cleaned)
    if val < 0:
        raise ValueError(f"帧号不可为负数: {val}")
    return (NumericFieldStatus.PRESENT, val)


class DatasetContract(ContractBase):
    """数据源注册契约."""

    dataset_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    data_modality: DataModality
    origin: DatasetOrigin
    source_uri: str | None = None
    source_sha256: str | None = Field(default=None, pattern=SHA256_HEX_PATTERN)
    license_note: str | None = None
    citation: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _enforce_synthetic_modality(self) -> DatasetContract:
        if (
            self.origin == DatasetOrigin.SYNTHETIC_GEOMETRY
            and self.data_modality != DataModality.VIDEO_ONLY
        ):
            raise ValueError("几何合成动画数据集仅允许注册为 video_only 模态")
        return self


class ExperimentRecordContract(ContractBase):
    """实验记录主索引契约（禁止工艺标量汇总表混入）."""

    record_id: str = Field(min_length=1)
    dataset_id: str = Field(min_length=1)
    batch_id: str = Field(min_length=1)
    source_record_id: str = Field(min_length=1)
    data_modality: DataModality
    origin: DatasetOrigin
    material_class: str = Field(min_length=1)
    material_grade: str | None = None
    standard_code: str | None = None
    strain_method: StrainMethod = StrainMethod.NONE
    auto_review_status: AutoReviewStatus = AutoReviewStatus.UNREVIEWED
    raw_metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _enforce_modality_and_origin_bounds(self) -> ExperimentRecordContract:
        if self.data_modality == DataModality.SCALAR_TABLE:
            raise ValueError(
                "scalar_table 数据集必须写入 scalar_benchmarks，禁止进入 experiment_records"
            )
        if self.data_modality == DataModality.VIDEO_ONLY and self.strain_method not in {
            StrainMethod.NONE,
            StrainMethod.UNKNOWN,
        }:
            raise ValueError("纯视频记录 (video_only) 不得声明力学曲线应变测量通道")
        if (
            self.data_modality in {DataModality.PUBLIC_CURVE_ONLY, DataModality.PAIRED_SELF_TEST}
            and self.strain_method == StrainMethod.NONE
        ):
            raise ValueError("包含力学曲线的实验记录必须声明非 none 的 strain_method")
        if (
            self.origin == DatasetOrigin.SYNTHETIC_GEOMETRY
            and self.data_modality != DataModality.VIDEO_ONLY
        ):
            raise ValueError(
                "Blender 参数化几何合成样本为定性运动学动画，仅允许作为 video_only 入库"
            )
        return self


class VisualSampleContract(ContractBase):
    """28 列拉伸视觉样本契约（五类 11 字段 + 数值状态无损保留）."""

    record_id: str = Field(min_length=1)
    data_modality: DataModality = DataModality.VIDEO_ONLY
    video_rel_path: str = Field(min_length=1)
    resolution: str | None = None
    duration_s: float | None = Field(default=None, gt=0.0)
    fps: float | None = Field(default=None, gt=0.0)
    total_frames: int | None = Field(default=None, ge=1)
    annotation_status: str = Field(min_length=1)
    fracture_state: FractureState
    fracture_mode: FractureMode
    fracture_location: FractureLocation
    fracture_time_status: NumericFieldStatus = NumericFieldStatus.UNLABELED
    fracture_time_s: float | None = Field(default=None, ge=0.0)
    frame_before_status: NumericFieldStatus = NumericFieldStatus.UNLABELED
    fracture_frame_before: int | None = Field(default=None, ge=0)
    frame_after_status: NumericFieldStatus = NumericFieldStatus.UNLABELED
    fracture_frame_after: int | None = Field(default=None, ge=0)
    time_bound_lower_s: float | None = Field(default=None, ge=0.0)
    time_bound_upper_s: float | None = Field(default=None, ge=0.0)
    anomaly_unclamped: VisualObservationValue
    anomaly_video: VisualObservationValue
    anomaly_explosive: VisualObservationValue
    phenom_elongation: VisualObservationValue
    phenom_necking: VisualObservationValue
    phenom_cracking: VisualObservationValue
    phenom_debonding: VisualObservationValue
    phenom_post_slip: VisualObservationValue
    annotation_note: str | None = None
    raw_row: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_visual_invariants(self) -> VisualSampleContract:
        if self.data_modality not in {DataModality.VIDEO_ONLY, DataModality.PAIRED_SELF_TEST}:
            raise ValueError("visual_samples 仅允许关联 video_only 或 paired_self_test 记录")
        for status_attr, val_attr in (
            ("fracture_time_status", "fracture_time_s"),
            ("frame_before_status", "fracture_frame_before"),
            ("frame_after_status", "fracture_frame_after"),
        ):
            st = getattr(self, status_attr)
            val = getattr(self, val_attr)
            if st == NumericFieldStatus.PRESENT and val is None:
                raise ValueError(f"{status_attr}=present 时 {val_attr} 不可为空")
            if st != NumericFieldStatus.PRESENT and val is not None:
                raise ValueError(f"{status_attr}={st.value} 时 {val_attr} 必须为 None")
        if (
            self.fracture_frame_before is not None
            and self.fracture_frame_after is not None
            and self.fracture_frame_before >= self.fracture_frame_after
        ):
            raise ValueError("断裂帧_前 必须严格小于 断裂帧_后")
        if (
            self.time_bound_lower_s is not None
            and self.time_bound_upper_s is not None
            and self.time_bound_lower_s >= self.time_bound_upper_s
        ):
            raise ValueError("断裂时间范围_下界 必须严格小于 断裂时间范围_上界")
        return self


class CurveRecordContract(ContractBase):
    """拉伸曲线元数据与特征提取契约."""

    curve_id: str = Field(min_length=1)
    record_id: str = Field(min_length=1)
    data_modality: DataModality = DataModality.PUBLIC_CURVE_ONLY
    source_file_rel: str = Field(min_length=1)
    source_sheet: str | None = None
    file_sha256: str = Field(pattern=SHA256_HEX_PATTERN)
    point_count: int = Field(ge=2)
    stress_convention: StressConvention
    strain_method: StrainMethod
    slope_is_apparent_crosshead: bool = False
    normalized_channels_path: str | None = Field(default=None, min_length=1)
    normalized_channels_sha256: str | None = Field(default=None, pattern=SHA256_HEX_PATTERN)
    slope_point_count: int | None = Field(default=None, ge=2)
    linear_slope_mpa: float | None = None
    linear_r2: float | None = Field(default=None, ge=0.0, le=1.0)
    slope_strain_range: tuple[float, float] | None = None
    peak_stress_mpa: float | None = None
    strain_at_peak: float | None = None
    load_drop_count: int | None = Field(default=None, ge=0)
    max_drop_ratio: float | None = Field(default=None, ge=0.0, le=1.0)
    extractor_version: str = Field(min_length=1)
    feature_params: dict[str, Any] = Field(default_factory=dict)
    rule_status: CurveRuleStatus = CurveRuleStatus.EXTRACTED_DESCRIPTIVE

    @model_validator(mode="after")
    def _guard_curve_modality_and_mechanics_semantics(self) -> CurveRecordContract:
        if self.data_modality not in {
            DataModality.PUBLIC_CURVE_ONLY,
            DataModality.PAIRED_SELF_TEST,
        }:
            raise ValueError(
                "curve_records 仅允许关联 public_curve_only 或 paired_self_test 记录"
            )
        if self.strain_method == StrainMethod.NONE:
            raise ValueError("曲线记录必须声明非 none 的 strain_method")
        if self.slope_strain_range is not None:
            low, high = self.slope_strain_range
            if low >= high:
                raise ValueError("slope_strain_range 下界必须严格小于上界")
        if self.stress_convention == StressConvention.LOAD_ONLY and (
            self.linear_slope_mpa is not None or self.peak_stress_mpa is not None
        ):
            raise ValueError(
                "stress_convention=load_only（无截面积换算应力）时不得填写以 MPa 计的斜率或峰值应力"
            )
        if (
            self.strain_method in {StrainMethod.CROSSHEAD_DISPLACEMENT, StrainMethod.UNKNOWN}
            and self.linear_slope_mpa is not None
            and not self.slope_is_apparent_crosshead
        ):
            raise ValueError(
                "横梁位移或未知应变通道提取线性段斜率时，必须置 slope_is_apparent_crosshead=True，"
                "禁止冒充引伸计/DIC 标距弹性模量"
            )
        if (
            self.strain_method in {StrainMethod.DIC_2D, StrainMethod.EXTENSOMETER}
            and self.slope_is_apparent_crosshead
        ):
            raise ValueError(
                "dic_2d 或 extensometer 标距应变通道不应标记 slope_is_apparent_crosshead=True"
            )
        if (self.normalized_channels_path is None) != (self.normalized_channels_sha256 is None):
            raise ValueError("normalized_channels_path and normalized_channels_sha256 must be paired")
        if self.linear_slope_mpa is not None and None in (
            self.linear_r2, self.slope_strain_range, self.slope_point_count, self.normalized_channels_path
        ):
            raise ValueError("linear_slope_mpa requires fit context and normalized channels")
        if self.max_drop_ratio is not None and not self.load_drop_count:
            raise ValueError("max_drop_ratio requires positive load_drop_count")
        toughness_errors = validate_curve_feature_params_toughness(
            self.stress_convention,
            self.feature_params,
            peak_stress_mpa=self.peak_stress_mpa,
            strain_method=self.strain_method,
        )
        if toughness_errors:
            raise ValueError("; ".join(toughness_errors))
        return self


class ScalarBenchmarkContract(ContractBase):
    """工艺参数-标量性能汇总表记录契约（物理隔离于时序曲线表）."""

    benchmark_id: str = Field(min_length=1)
    dataset_id: str = Field(min_length=1)
    batch_id: str = Field(min_length=1)
    data_modality: DataModality = DataModality.SCALAR_TABLE
    source_row_id: str = Field(min_length=1)
    material_class: str = Field(min_length=1)
    material_grade: str | None = None
    raw_row: dict[str, Any] = Field(min_length=1)
    process_params: dict[str, Any] = Field(min_length=1)
    reported_metrics: dict[str, Any] = Field(min_length=1)
    source_doi: str | None = None

    @model_validator(mode="after")
    def _enforce_scalar_modality(self) -> ScalarBenchmarkContract:
        if self.data_modality != DataModality.SCALAR_TABLE:
            raise ValueError("ScalarBenchmarkContract 仅允许 data_modality=scalar_table")
        if self.source_doi:
            self.source_doi = self.source_doi.lower()
        physics = validate_scalar_metrics(
            self.reported_metrics,
            material_class=self.material_class,
            process_params=self.process_params,
        )
        if physics.errors:
            raise ValueError("; ".join(err.message for err in physics.errors))
        return self


class ValidityReviewContract(ContractBase):
    """自动复核标记与人工审查结论物理分流契约."""

    review_id: str = Field(min_length=1)
    record_id: str = Field(min_length=1)
    entry_kind: ValidityEntryKind
    rule_version: str | None = None
    flag_code: str | None = None
    human_verdict: HumanVerdict | None = None
    reviewer: str | None = None
    rationale: str = Field(min_length=1)
    evidence: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _separate_auto_flag_from_human_verdict(self) -> ValidityReviewContract:
        if self.entry_kind == ValidityEntryKind.AUTO_FLAG:
            if not self.flag_code:
                raise ValueError("auto_flag 记录必须提供具体的 flag_code")
            if self.human_verdict is not None:
                raise ValueError("自动化复核标记严禁直接填写 human_verdict（防一刀切判废）")
            if not self.rule_version:
                raise ValueError("auto_flag requires rule_version")
        elif self.entry_kind == ValidityEntryKind.HUMAN_VERDICT and (
            self.human_verdict is None or not self.reviewer or self.rule_version is not None
        ):
            raise ValueError("human_verdict 记录必须同时提供人工结论与 reviewer 身份")
        return self


class ReviewedSourceContract(ContractBase):
    review_status: ReviewStatus
    reviewer: str | None = None
    reviewed_at: str | None = None

    @model_validator(mode="after")
    def _require_review_metadata(self) -> ReviewedSourceContract:
        if self.review_status == ReviewStatus.HUMAN_APPROVED and not (self.reviewer and self.reviewed_at):
            raise ValueError("human_approved requires reviewer and reviewed_at")
        return self


class KnowledgeSourceContract(ReviewedSourceContract):
    """标准条款摘要与开放获取论文来源契约（硬阻断标准全文解析）."""

    source_id: str = Field(min_length=1)
    source_kind: KnowledgeSourceKind
    title: str = Field(min_length=1)
    standard_code: str | None = None
    standard_version: str | None = None
    doi: str | None = None
    year: int | None = Field(default=None, ge=1900, le=2100)
    license_note: str | None = None
    fulltext_allowed: bool = False
    local_rel_path: str | None = None
    file_sha256: str | None = Field(default=None, pattern=SHA256_HEX_PATTERN)
    review_status: ReviewStatus = ReviewStatus.DRAFT_UNVERIFIED

    @model_validator(mode="after")
    def _enforce_copyright_and_identifiers(self) -> KnowledgeSourceContract:
        if self.source_kind == KnowledgeSourceKind.STANDARD_SUMMARY:
            if self.fulltext_allowed:
                raise ValueError("标准摘要源 (standard_summary) 严禁设置 fulltext_allowed=True")
            if not self.standard_code or not self.standard_version:
                raise ValueError("标准摘要源必须同时提供 standard_code 与 standard_version")
        elif self.source_kind == KnowledgeSourceKind.OA_PAPER:
            if not self.doi:
                raise ValueError("开放获取论文源 (oa_paper) 必须提供规范化 DOI")
            self.doi = self.doi.lower()
            if not self.doi:
                raise ValueError("规范化后的 DOI 不可为空")
        if self.fulltext_allowed and not self.license_note:
            raise ValueError("fulltext_allowed requires license_note")
        return self


class OAPaperEntryContract(ReviewedSourceContract):
    source_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    doi: str = Field(min_length=1)
    year: int = Field(ge=1900, le=2100)
    material_class: str | None = None
    license_note: str | None = None
    fulltext_allowed: bool = Field(False, strict=True)
    local_rel_path: str | None = None
    expected_sha256: str | None = Field(None, pattern=SHA256_HEX_PATTERN)
    review_status: ReviewStatus = ReviewStatus.DRAFT_UNVERIFIED
    manual_summary: str | None = None

    @field_validator("source_id", "expected_sha256", mode="before")
    @classmethod
    def _unpadded(cls, value):
        if isinstance(value, str) and value != value.strip():
            raise ValueError("unexpected surrounding whitespace")
        return value

    @field_validator("local_rel_path", mode="before")
    @classmethod
    def _portable_path(cls, value):
        if isinstance(value, str) and (
            re.search(r'[\\\\<>:"|?*\x00-\x1f]', value)
            or any(
                not p or p.endswith(".") or p != p.strip() or PureWindowsPath(p).is_reserved()
                for p in value.split("/")
            )
        ):
            raise ValueError("expected portable relative local_rel_path")
        return value

    @model_validator(mode="after")
    def _license_gate(self):
        self.doi = self.doi.lower()
        if self.fulltext_allowed:
            if not (self.license_note and self.local_rel_path):
                raise ValueError("fulltext_allowed requires license_note and local_rel_path")
        elif self.local_rel_path is not None or self.expected_sha256 is not None:
            raise ValueError(
                "fulltext_allowed=False forbids local_rel_path and expected_sha256; "
                "unlicensed entries may only store metadata and manual_summary"
            )
        return self


class OAPaperManifestContract(ContractBase):
    papers: list[OAPaperEntryContract]

    @model_validator(mode="after")
    def _unique_entries(self):
        for key in ("source_id", "doi"):
            if len({getattr(p, key) for p in self.papers}) != len(self.papers):
                raise ValueError(f"duplicate {key}")
        return self


class StandardSeedEntryContract(ReviewedSourceContract):
    """data/standards/standards_seed.yaml 条目完整性契约."""

    source_id: str = Field(min_length=1)
    standard_code: str = Field(min_length=1)
    standard_version: str = Field(min_length=1)
    title: str = Field(min_length=1)
    material_class: str = Field(min_length=1)
    review_status: ReviewStatus
    year: int = Field(ge=1900, le=2100)
    scope_summary: str = Field(min_length=1)
    validity_notes: str = Field(min_length=1)


class RetrievalChunkContract(ContractBase):
    """检索块契约（阻止未开放全文版权的标准源生成 parsed_text/parsed_table 切片）."""

    chunk_id: str = Field(min_length=1)
    source_id: str = Field(min_length=1)
    fulltext_allowed: bool = False
    chunk_index: int = Field(ge=0)
    origin_type: ChunkOriginType
    section_path: str | None = None
    page_no: int | None = Field(default=None, ge=1)
    content: str = Field(min_length=1)
    content_sha256: str = Field(pattern=SHA256_HEX_PATTERN)
    material_class: str | None = None
    chunker_version: str = Field(min_length=1)

    @model_validator(mode="after")
    def _guard_fulltext_origin(self) -> RetrievalChunkContract:
        if not self.fulltext_allowed and self.origin_type != ChunkOriginType.MANUAL_SUMMARY:
            raise ValueError(
                "fulltext_allowed=False 的知识源仅允许生成 manual_summary 检索块，禁止全文解析切片"
            )
        if not _HEX64_RE.match(self.content_sha256):
            raise ValueError("content_sha256 必须为 64 位小写十六进制字符串")
        return self


class KGEntityContract(ContractBase):
    """五类领域实体契约."""

    entity_id: str = Field(min_length=1)
    category: EntityCategory
    canonical_name: str = Field(min_length=1)
    aliases: list[str] = Field(default_factory=list)
    properties: dict[str, Any] = Field(default_factory=dict)


class KGAssertionContract(ContractBase):
    """知识图谱三元组断言契约（严格绑定互斥证据源且拒绝几何合成动画冒充实验观察）."""

    assertion_id: str = Field(min_length=1)
    subject_id: str = Field(min_length=1)
    predicate: str = Field(min_length=1)
    object_id: str = Field(min_length=1)
    assertion_kind: AssertionKind
    source_id: str | None = None
    source_kind: KnowledgeSourceKind | None = None
    experiment_record_id: str | None = None
    record_origin: DatasetOrigin | None = None
    evidence_locator: str = Field(min_length=1)
    evidence_quote: str = Field(min_length=1)
    qualifiers: dict[str, Any] = Field(default_factory=dict)
    review_status: ReviewStatus = ReviewStatus.DRAFT_UNVERIFIED
    reviewer: str | None = None

    @model_validator(mode="after")
    def _enforce_evidence_binding(self) -> KGAssertionContract:
        if self.assertion_kind == AssertionKind.STANDARD_RULE:
            if (
                not self.source_id
                or self.source_kind != KnowledgeSourceKind.STANDARD_SUMMARY
                or self.experiment_record_id is not None
                or self.record_origin is not None
            ):
                raise ValueError(
                    "standard_rule 断言必须且仅能绑定 source_kind=standard_summary 的知识源"
                )
        elif self.assertion_kind == AssertionKind.LITERATURE_CLAIM:
            if (
                not self.source_id
                or self.source_kind != KnowledgeSourceKind.OA_PAPER
                or self.experiment_record_id is not None
                or self.record_origin is not None
            ):
                raise ValueError(
                    "literature_claim 断言必须且仅能绑定 source_kind=oa_paper 的知识源"
                )
        elif self.assertion_kind == AssertionKind.EXPERIMENTAL_OBSERVATION and (
            not self.experiment_record_id
            or self.record_origin
            not in {DatasetOrigin.REAL_EXPERIMENT, DatasetOrigin.PUBLIC_DATASET}
            or self.source_id is not None
            or self.source_kind is not None
        ):
            raise ValueError(
                "experimental_observation 断言必须且仅能绑定真实或公开实验记录（禁止绑定几何合成动画）"
            )
        if self.review_status == ReviewStatus.HUMAN_APPROVED and not self.reviewer:
            raise ValueError("标记为 human_approved 的图谱断言必须记录非空审核人 reviewer")
        return self
