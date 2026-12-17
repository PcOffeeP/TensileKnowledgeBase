"""核心领域枚举定义，统一约束数据模态、应变方式、五态视觉标签、复核状态与图谱证据层级."""

from enum import StrEnum


class DataModality(StrEnum):
    """数据集与记录模态分层."""

    VIDEO_ONLY = "video_only"
    PUBLIC_CURVE_ONLY = "public_curve_only"
    PAIRED_SELF_TEST = "paired_self_test"
    SCALAR_TABLE = "scalar_table"


class DatasetOrigin(StrEnum):
    """数据产生源性质."""

    REAL_EXPERIMENT = "real_experiment"
    SYNTHETIC_GEOMETRY = "synthetic_geometry"
    PUBLIC_DATASET = "public_dataset"


class StrainMethod(StrEnum):
    """应变或延伸测量方式，严禁横梁位移静默冒充标距真应变."""

    NONE = "none"
    UNKNOWN = "unknown"
    DIC_2D = "dic_2d"
    EXTENSOMETER = "extensometer"
    CROSSHEAD_DISPLACEMENT = "crosshead_displacement"
    MIXED = "mixed"


class StressConvention(StrEnum):
    """应力计算口径."""

    ENGINEERING = "engineering"
    TRUE = "true"
    LOAD_ONLY = "load_only"
    UNKNOWN = "unknown"


class CurveRuleStatus(StrEnum):
    """曲线特征规则验证状态（区分公开实测已验证与待实测数据补充的标准规则框架）."""

    EXTRACTED_DESCRIPTIVE = "extracted_descriptive"
    VERIFIED_EMPIRICAL = "verified_empirical"
    RULE_FRAMEWORK_PENDING_DATA = "rule_framework_pending_data"


class CurveAutoFlagCode(StrEnum):
    PRE_PEAK_LOAD_DROP = "curve_pre_peak_load_drop"
    LOW_LINEAR_R2 = "curve_low_linear_r2"
    INSUFFICIENT_FIT_POINTS = "curve_insufficient_fit_points"
    YIELD_TO_MODULUS_ANOMALY = "curve_yield_to_modulus_anomaly"
    YIELD_TO_MODULUS_UNIT_MISMATCH = "curve_yield_to_modulus_unit_mismatch"


class VisualAutoFlagCode(StrEnum):
    CLAMPING_SLIP = "clamping_slip"
    GRIP_REGION_FAILURE = "grip_region_failure"
    VIDEO_QUALITY_ANOMALY = "video_quality_anomaly"
    OUT_OF_GAUGE_FRACTURE = "out_of_gauge_fracture"
    EXPLOSIVE_FRACTURE = "explosive_fracture"
    UNREADABLE_ANNOTATION = "unreadable_annotation"


class AutoReviewStatus(StrEnum):
    """自动复核状态（自动化代码仅允许写此枚举，不可直接给出最终有效/无效结论）."""

    UNREVIEWED = "unreviewed"
    PASS_PRELIMINARY = "pass_preliminary"
    REVIEW_REQUIRED = "review_required"


class ValidityEntryKind(StrEnum):
    """复核记录类型."""

    AUTO_FLAG = "auto_flag"
    HUMAN_VERDICT = "human_verdict"


class HumanVerdict(StrEnum):
    """人工有效性审查结论."""

    VALID = "valid"
    INVALID = "invalid"
    INCONCLUSIVE = "inconclusive"


class VisualObservationValue(StrEnum):
    """视觉异常与现象字段五态取值（严格保留 是/否/无/无法判断/未标注）."""

    YES = "是"
    NO = "否"
    NONE = "无"
    UNCERTAIN = "无法判断"
    UNLABELED = "未标注"


class FractureState(StrEnum):
    """源视频与样本级断裂状态受控取值."""

    UNFRACTURED = "未断裂"
    FRACTURED = "发生断裂"
    ALREADY_FRACTURED = "已断裂"
    UNCERTAIN = "无法判断"
    UNLABELED = "未标注"


class FractureMode(StrEnum):
    """断裂模式受控取值."""

    BRITTLE = "脆性断裂"
    DUCTILE = "韧性断裂"
    MIXED = "半脆半韧断裂"
    NONE = "无"
    UNCERTAIN = "无法判断"
    UNLABELED = "未标注"


class FractureLocation(StrEnum):
    """断裂位置受控取值."""

    IN_GAUGE = "标距内"
    OUT_OF_GAUGE_NON_ROOT = "标距外非根部"
    GRIP_ROOT = "夹持根部"
    NONE = "无"
    UNCERTAIN = "无法判断"
    UNLABELED = "未标注"


class NumericFieldStatus(StrEnum):
    """数值型时间/帧号列状态（区分有数值、源表显式填'无'与未标注空白）."""

    PRESENT = "present"
    NONE = "无"
    UNLABELED = "未标注"


class KnowledgeSourceKind(StrEnum):
    """知识源类型（标准摘要严禁开启全文解析）."""

    STANDARD_SUMMARY = "standard_summary"
    OA_PAPER = "oa_paper"


class ChunkOriginType(StrEnum):
    """检索块生成来源."""

    PARSED_TEXT = "parsed_text"
    PARSED_TABLE = "parsed_table"
    MANUAL_SUMMARY = "manual_summary"


class EntityCategory(StrEnum):
    """材料拉伸领域五类规范实体."""

    MATERIAL_PROCESS = "material_process"
    SPECIMEN_STANDARD = "specimen_standard"
    CURVE_FEATURE = "curve_feature"
    VISUAL_PHENOMENON = "visual_phenomenon"
    FAILURE_CRITERION = "failure_criterion"


class AssertionKind(StrEnum):
    """知识图谱三元组证据身份分层."""

    STANDARD_RULE = "standard_rule"
    LITERATURE_CLAIM = "literature_claim"
    EXPERIMENTAL_OBSERVATION = "experimental_observation"


class ReviewStatus(StrEnum):
    """标准摘要与知识图谱断言的人工审核状态."""

    DRAFT_UNVERIFIED = "draft_unverified"
    HUMAN_APPROVED = "human_approved"
    REJECTED = "rejected"
