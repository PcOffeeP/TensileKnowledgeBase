"""经公开标准与力学教材核验的单调拉伸物理语义校验与换算纯函数模块.

依据 ISO 6892-1 / ASTM E8、ISO 527-1/-2 / ASTM D638、Dieter《Mechanical Metallurgy》与
Callister《Materials Science and Engineering》提供 5 项共享纯函数能力，供 Pydantic 契约、
曲线特征提取器与 `tkb audit` 只读账本核验单一真源复用（零第三方数值依赖，不依赖 numpy）：

1. 规则 1（工程口径强度序关系）：$R_{p0.2} / \\sigma_y \\le R_m$、$R_{eL} \\le R_{eH}$；
   脆性无屈服合法、禁止拿 $\\sigma_y$ 与断裂应力 $\\sigma_b$ 比较、$R_{eH} > R_m$ 仅作软提示。
2. 规则 2（塑性指标几何界与同口径序关系）：$0 \\le Z < 1$、塑对塑 $0 \\le A_g \\le A$、
   总对总 $0 \\le A_{gt} \\le A_t$、$A > 0$；严禁跨口径比较 $A_{gt}$ 与 $A$。
3. 规则 3（工程曲线静力韧度 $U_T$ 数学边界）：仅限 `stress_convention == 'engineering'`，
   对断后负向振铃钳零并沿前进单调应变包络（含同应变断裂更新与重载交点插值）梯形积分，
   强制 $0 < U_T \\le R_m \\cdot \\Delta\\varepsilon (1 + 10^{-6})$。
4. 规则 4（预颈缩真应力-真应变换算守卫）：严格守住 `stress_convention == 'engineering'`、
   致密金属（`material_class == '金属'`）与 $\\varepsilon \\le \\varepsilon_{\\text{peak}}$ 三道前提。
5. 规则 5（$\\sigma_y / E$ 弹性极限应变数量级探针）：按材料大类分流合理窗，并捕获高危单位错位
   （比值 $> 0.5$ 或 $< 10^{-5}$）；非纯标距模量（横梁位移/未知/混合来源）严格跳过。
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from tensile_kb.domain.enums import StrainMethod, StressConvention

SCALAR_PHYSICS_RULE_VERSION = "scalar_physics_v1"

STRENGTH_ORDER_TOL_MPA = 1e-9
RATIO_ORDER_TOL = 1e-9
TOUGHNESS_UPPER_REL_TOL = 1e-6
PEAK_STRAIN_TOL = 1e-12
DUPLICATE_METRIC_REL_TOL = 1e-6

EXTREME_YIELD_MODULUS_RATIO_MIN = 1e-5
EXTREME_YIELD_MODULUS_RATIO_MAX = 0.5

YIELD_TO_MODULUS_WINDOWS: dict[str, tuple[float, float]] = {
    "金属": (2e-4, 2.5e-2),
    "高分子": (1e-3, 1.5e-1),
    "复材": (1e-3, 1.5e-1),
}

_MATERIAL_CLASS_ALIASES: dict[str, str] = {
    "金属": "金属",
    "metal": "金属",
    "高分子": "高分子",
    "聚合物": "高分子",
    "polymer": "高分子",
    "复材": "复材",
    "复合材料": "复材",
    "composite": "复材",
    "陶瓷": "陶瓷",
    "ceramic": "陶瓷",
}

GAUGE_STRAIN_METHODS: frozenset[str] = frozenset(
    {StrainMethod.DIC_2D.value, StrainMethod.EXTENSOMETER.value}
)
NON_GAUGE_STRAIN_METHODS: frozenset[str] = frozenset(
    {
        StrainMethod.CROSSHEAD_DISPLACEMENT.value,
        StrainMethod.UNKNOWN.value,
        StrainMethod.MIXED.value,
        StrainMethod.NONE.value,
    }
)
_NON_GAUGE_MODULUS_SOURCES: frozenset[str] = frozenset(
    {
        "crosshead",
        "crosshead_displacement",
        "apparent",
        "apparent_crosshead",
        "unknown",
        "mixed",
        "none",
    }
)

# 标量性能表标准键名与显式单位后缀约定（未带明确单位后缀的键保守跳过，严禁猜测单位）。
STRESS_UNIT_TO_MPA: dict[str, float] = {
    "mpa": 1.0,
    "gpa": 1000.0,
    "kpa": 0.001,
    "pa": 1e-6,
}

RATIO_UNIT_TO_RATIO: dict[str, float] = {
    "ratio": 1.0,
    "pct": 0.01,
    "percent": 0.01,
}

# 注意：stress_at_break / fracture_stress / sigma_b 绝不映射为 tensile_strength，
# 避免高分子冷拉颈缩后 sigma_b < sigma_y 被误判；apparent_modulus / crosshead_modulus
# 绝不映射为 youngs_modulus，避免横梁表观斜率冒充标距真模量。
_STRESS_PREFIX_TO_CANONICAL: dict[str, str] = {
    "tensile_strength": "tensile_strength",
    "ultimate_tensile_strength": "tensile_strength",
    "rm": "tensile_strength",
    "uts": "tensile_strength",
    "sigma_m": "tensile_strength",
    "yield_strength": "yield_strength",
    "rp02": "yield_strength",
    "rp0_2": "yield_strength",
    "proof_strength_02": "yield_strength",
    "sigma_y": "yield_strength",
    "lower_yield_strength": "lower_yield_strength",
    "rel": "lower_yield_strength",
    "r_el": "lower_yield_strength",
    "upper_yield_strength": "upper_yield_strength",
    "reh": "upper_yield_strength",
    "r_eh": "upper_yield_strength",
    "youngs_modulus": "youngs_modulus",
    "elastic_modulus": "youngs_modulus",
    "tensile_modulus": "youngs_modulus",
    "modulus": "youngs_modulus",
    "e": "youngs_modulus",
}

_RATIO_PREFIX_TO_CANONICAL: dict[str, str] = {
    "reduction_of_area": "reduction_of_area",
    "z": "reduction_of_area",
    "ag": "ag",
    "uniform_plastic_elongation": "ag",
    "plastic_elongation_at_max_force": "ag",
    "a": "a",
    "elongation_after_fracture": "a",
    "plastic_elongation_after_fracture": "a",
    "agt": "agt",
    "total_elongation_at_max_force": "agt",
    "at": "at",
    "total_elongation_at_fracture": "at",
}

STATIC_TOUGHNESS_METHOD = "forward_strain_trapezoid_clamped_nonneg_stress"
FRACTURE_COLLAPSE_FLOOR_RATIO = 0.05
FRACTURE_RELOAD_REJECT_RATIO = 0.20
INITIAL_ORIGIN_MAX_STRAIN_ABS = 0.005
INITIAL_ORIGIN_MAX_STRAIN_FRAC = 0.05
INITIAL_ORIGIN_MAX_STRESS_RATIO = 0.10


@dataclass(frozen=True)
class PhysicsFinding:
    """单条物理语义校验发现（区分硬拦截 error 与非阻断软告警 warning）."""

    code: str
    rule: str
    severity: Literal["error", "warning"]
    message: str
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ScalarPhysicsReport:
    """标量性能物理校验结构化结果."""

    errors: tuple[PhysicsFinding, ...]
    warnings: tuple[PhysicsFinding, ...]
    parsed_metrics: dict[str, float]

    @property
    def ok(self) -> bool:
        return not self.errors


@dataclass(frozen=True)
class YieldToModulusEvaluation:
    """sigma_y / E 弹性极限应变数量级评估结果."""

    ratio: float
    status: Literal["ok", "ok_no_material_window", "out_of_material_window", "extreme_unit_mismatch"]
    normalized_material_class: str | None
    expected_window: tuple[float, float] | None
    message: str


@dataclass(frozen=True)
class StaticToughnessResult:
    """工程应力-应变曲线区间能量积分与确认断裂静力韧度 U_T 计算结果."""

    toughness_mj_m3: float | None
    recorded_interval_energy_mj_m3: float | None
    upper_bound_mj_m3: float | None
    recorded_interval_upper_bound_mj_m3: float | None
    peak_stress_clamped_mpa: float
    strain_span: float
    recorded_interval_strain_span: float
    skipped_backstep_points: int
    fracture_drop_observed: bool = False
    fracture_index: int | None = None
    method: str = STATIC_TOUGHNESS_METHOD
    skip_reason: str | None = None


@dataclass(frozen=True)
class TrueStressStrainResult:
    """致密金属预颈缩工程曲线换算真应力-真应变结果."""

    true_strain: tuple[float, ...]
    true_stress_mpa: tuple[float, ...]
    peak_index: int
    peak_strain: float
    peak_engineering_stress_mpa: float


def normalize_material_class(material_class: str | None) -> str | None:
    """将材料大类标签规范化为 金属 / 高分子 / 复材 / 陶瓷；未识别返回 None."""
    if not material_class:
        return None
    return _MATERIAL_CLASS_ALIASES.get(material_class.strip().lower())


def is_dense_metal_label(material_class: str | None) -> bool:
    """规则 4 严格标签校验：仅允许精确的致密金属大类标签 '金属'（不含前后空白或英文别名）."""
    return isinstance(material_class, str) and material_class == "金属"


def _finite_number(value: Any, *, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{field_name} 必须为有限实数，实际收到 {value!r}")
    try:
        num = float(value)
    except OverflowError as exc:
        raise ValueError(f"{field_name} 数值超出有限浮点表示范围") from exc
    if not math.isfinite(num):
        raise ValueError(f"{field_name} 不可为 NaN 或无穷大，实际收到 {value!r}")
    return num


def _resolve_scalar_metric_key(raw_key: str) -> tuple[str, float] | None:
    cleaned = raw_key.strip().lower()
    prefix, sep, unit = cleaned.rpartition("_")
    if not sep or not prefix:
        return None
    if unit in STRESS_UNIT_TO_MPA and prefix in _STRESS_PREFIX_TO_CANONICAL:
        return (_STRESS_PREFIX_TO_CANONICAL[prefix], STRESS_UNIT_TO_MPA[unit])
    if unit in RATIO_UNIT_TO_RATIO and prefix in _RATIO_PREFIX_TO_CANONICAL:
        return (_RATIO_PREFIX_TO_CANONICAL[prefix], RATIO_UNIT_TO_RATIO[unit])
    return None


def _scalar_modulus_is_non_gauge(
    reported_metrics: Mapping[str, Any],
    process_params: Mapping[str, Any] | None = None,
) -> bool:
    """判定标量记录是否显式声明其模量/应变来自非标距通道（横梁位移、未知或混合来源）."""
    sources = [reported_metrics]
    if process_params:
        sources.append(process_params)
    for mapping in sources:
        for raw_key, raw_val in mapping.items():
            if not isinstance(raw_key, str):
                continue
            key = raw_key.strip().lower()
            if key in {"slope_is_apparent_crosshead", "modulus_is_apparent_crosshead"} and (
                raw_val is True
                or (isinstance(raw_val, str) and raw_val.strip().lower() in {"true", "1"})
            ):
                return True
            if (
                key in {"strain_method", "modulus_strain_method", "modulus_source"}
                and isinstance(raw_val, str)
                and (
                    raw_val.strip().lower() in NON_GAUGE_STRAIN_METHODS
                    or raw_val.strip().lower() in _NON_GAUGE_MODULUS_SOURCES
                )
            ):
                return True
    return False


def evaluate_yield_to_modulus(
    yield_stress_mpa: float,
    modulus_mpa: float,
    material_class: str | None = None,
) -> YieldToModulusEvaluation:
    """规则 5：按材料大类评估同量纲无量纲比值 sigma_y / E."""
    sigma_y = _finite_number(yield_stress_mpa, field_name="yield_stress_mpa")
    modulus = _finite_number(modulus_mpa, field_name="modulus_mpa")
    if sigma_y <= 0.0:
        raise ValueError(f"yield_stress_mpa 必须为正数，实际为 {sigma_y}")
    if modulus <= 0.0:
        raise ValueError(f"modulus_mpa 必须为正数，实际为 {modulus}")

    ratio = sigma_y / modulus
    norm_cls = normalize_material_class(material_class)
    window = YIELD_TO_MODULUS_WINDOWS.get(norm_cls) if norm_cls else None

    if ratio > EXTREME_YIELD_MODULUS_RATIO_MAX or ratio < EXTREME_YIELD_MODULUS_RATIO_MIN:
        return YieldToModulusEvaluation(
            ratio=ratio,
            status="extreme_unit_mismatch",
            normalized_material_class=norm_cls,
            expected_window=window,
            message=(
                f"规则 5 高危单位错位：sigma_y / E = {ratio:.6g} 越出极端物理界 "
                f"[{EXTREME_YIELD_MODULUS_RATIO_MIN:g}, {EXTREME_YIELD_MODULUS_RATIO_MAX:g}]"
                "（疑似 MPa/GPa 差 1000 倍或 %/小数混用）"
            ),
        )
    if window is not None:
        low, high = window
        if ratio < low or ratio > high:
            return YieldToModulusEvaluation(
                ratio=ratio,
                status="out_of_material_window",
                normalized_material_class=norm_cls,
                expected_window=window,
                message=(
                    f"规则 5 软告警：{norm_cls} 的 sigma_y / E = {ratio:.6g} 超出合理弹性极限应变窗 "
                    f"[{low:g}, {high:g}]"
                ),
            )
        return YieldToModulusEvaluation(
            ratio=ratio,
            status="ok",
            normalized_material_class=norm_cls,
            expected_window=window,
            message=f"sigma_y / E = {ratio:.6g} 位于 {norm_cls} 合理窗 [{low:g}, {high:g}] 内",
        )
    return YieldToModulusEvaluation(
        ratio=ratio,
        status="ok_no_material_window",
        normalized_material_class=norm_cls,
        expected_window=None,
        message=f"sigma_y / E = {ratio:.6g} 未触发极端单位错位（材料大类 {material_class!r} 无专属软窗）",
    )


def validate_scalar_metrics(
    reported_metrics: Mapping[str, Any],
    *,
    material_class: str | None = None,
    process_params: Mapping[str, Any] | None = None,
) -> ScalarPhysicsReport:
    """规则 1、2 与规则 5（标量表侧）：核验 `reported_metrics` 的物理语义一致性.

    - 未知键或无明确单位后缀的键保守跳过，不猜测单位；
    - 同义键顺序无关：对所有显式取值做硬边界检查，并统一比较最值防后键覆盖前键；
    - 脆性材料缺失屈服强度（或显式为 None）完全合法；
    - 高分子屈服应力 sigma_y 绝不与断裂应力 sigma_b 比较；
    - 延伸率仅在同口径下比较（塑对塑 A_g <= A、总对总 A_gt <= A_t），严禁比较 A_gt 与 A；
    - 若记录显式声明横梁位移/未知/混合应变或表观模量，跳过规则 5 避免误判。
    """
    errors: list[PhysicsFinding] = []
    warnings: list[PhysicsFinding] = []
    parsed_entries: dict[str, list[tuple[str, float]]] = {}

    for raw_key in sorted(k for k in reported_metrics if isinstance(k, str)):
        raw_value = reported_metrics[raw_key]
        resolved = _resolve_scalar_metric_key(raw_key)
        if resolved is None or raw_value is None:
            continue
        canonical, scale = resolved
        try:
            scaled = _finite_number(raw_value, field_name=raw_key) * scale
            if not math.isfinite(scaled):
                raise ValueError(f"{raw_key} 换算后非有限值")
        except (ValueError, TypeError) as exc:
            errors.append(
                PhysicsFinding(
                    code="invalid_metric_value",
                    rule="scalar_type",
                    severity="error",
                    message=str(exc),
                    details={"key": raw_key},
                )
            )
            continue
        parsed_entries.setdefault(canonical, []).append((raw_key, scaled))

    # 顺序无关的同义键冲突检查与规范值汇总
    parsed: dict[str, float] = {}
    for canonical, items in sorted(parsed_entries.items()):
        vals = [v for _, v in items]
        lo_val, hi_val = min(vals), max(vals)
        tol = DUPLICATE_METRIC_REL_TOL * max(1.0, abs(lo_val), abs(hi_val))
        if len(items) > 1 and (hi_val - lo_val) > tol:
            errors.append(
                PhysicsFinding(
                    code="duplicate_metric_conflict",
                    rule="scalar_consistency",
                    severity="error",
                    message=(
                        f"同义标量指标冲突：{items[0][0]}={items[0][1]:.6g} 与 "
                        f"{items[-1][0]}={items[-1][1]:.6g}（统一换算后不一致）"
                    ),
                    details={"canonical": canonical, "keys": [k for k, _ in items]},
                )
            )
        parsed[canonical] = sum(vals) / len(vals)

    def _vals(field_key: str) -> list[float]:
        return [v for _, v in parsed_entries.get(field_key, ())]

    # 基础正性校验（对每个显式同义取值均生效，防止被后键掩盖）
    for field_key, label in (
        ("tensile_strength", "工程抗拉强度 R_m / sigma_m"),
        ("yield_strength", "屈服强度 R_p0.2 / sigma_y"),
        ("lower_yield_strength", "下屈服强度 R_eL"),
        ("upper_yield_strength", "上屈服强度 R_eH"),
        ("youngs_modulus", "弹性模量 E"),
    ):
        vals = _vals(field_key)
        if vals and min(vals) <= 0.0:
            bad = min(vals)
            errors.append(
                PhysicsFinding(
                    code=f"non_positive_{field_key}",
                    rule="rule_1_strength_bounds",
                    severity="error",
                    message=f"规则 1：{label} 必须为正数，实际为 {bad:.6g} MPa",
                    details={"field": field_key, "value_mpa": bad},
                )
            )

    # 规则 1：工程口径强度序关系（按最严格显式取值对比，顺序无关）
    rp02_vals = _vals("yield_strength")
    rm_vals = _vals("tensile_strength")
    if rp02_vals and rm_vals:
        rp02_hi, rm_lo = max(rp02_vals), min(rm_vals)
        if rp02_hi > rm_lo + STRENGTH_ORDER_TOL_MPA:
            errors.append(
                PhysicsFinding(
                    code="yield_exceeds_tensile_strength",
                    rule="rule_1_strength_order",
                    severity="error",
                    message=(
                        f"规则 1：工程口径下屈服强度 ({rp02_hi:.6g} MPa) 不得超过抗拉强度 ({rm_lo:.6g} MPa)"
                    ),
                    details={"yield_strength_mpa": rp02_hi, "tensile_strength_mpa": rm_lo},
                )
            )

    rel_vals = _vals("lower_yield_strength")
    reh_vals = _vals("upper_yield_strength")
    if rel_vals and reh_vals:
        rel_hi, reh_lo = max(rel_vals), min(reh_vals)
        if rel_hi > reh_lo + STRENGTH_ORDER_TOL_MPA:
            errors.append(
                PhysicsFinding(
                    code="lower_yield_exceeds_upper_yield",
                    rule="rule_1_strength_order",
                    severity="error",
                    message=(
                        f"规则 1：下屈服强度 R_eL ({rel_hi:.6g} MPa) 不得超过上屈服强度 R_eH ({reh_lo:.6g} MPa)"
                    ),
                    details={"lower_yield_strength_mpa": rel_hi, "upper_yield_strength_mpa": reh_lo},
                )
            )

    if reh_vals and rm_vals:
        reh_hi, rm_lo = max(reh_vals), min(rm_vals)
        if reh_hi > rm_lo + STRENGTH_ORDER_TOL_MPA:
            warnings.append(
                PhysicsFinding(
                    code="upper_yield_exceeds_tensile_strength",
                    rule="rule_1_strength_order_soft",
                    severity="warning",
                    message=(
                        f"规则 1 软提示：上屈服强度 R_eH ({reh_hi:.6g} MPa) 高于抗拉强度 R_m ({rm_lo:.6g} MPa)，"
                        "请核实是否属于强上屈服峰情形"
                    ),
                    details={"upper_yield_strength_mpa": reh_hi, "tensile_strength_mpa": rm_lo},
                )
            )

    # 规则 2：塑性指标几何界与同口径序关系（对全部显式取值检查，顺序无关）
    z_vals = _vals("reduction_of_area")
    if z_vals and (min(z_vals) < 0.0 or max(z_vals) >= 1.0):
        bad_z = min(z_vals) if min(z_vals) < 0.0 else max(z_vals)
        errors.append(
            PhysicsFinding(
                code="reduction_of_area_out_of_bounds",
                rule="rule_2_plasticity_bounds",
                severity="error",
                message=(
                    f"规则 2：断面收缩率 Z 必须满足 0 <= Z < 1 (0% <= Z < 100%)，实际为 {bad_z:.6g}"
                ),
                details={"reduction_of_area_ratio": bad_z},
            )
        )

    a_vals = _vals("a")
    if a_vals and min(a_vals) <= 0.0:
        bad_a = min(a_vals)
        errors.append(
            PhysicsFinding(
                code="elongation_after_fracture_non_positive",
                rule="rule_2_plasticity_bounds",
                severity="error",
                message=f"规则 2：已断裂标量记录的断后伸长率 A 必须满足 A > 0，实际为 {bad_a:.6g}",
                details={"a_ratio": bad_a},
            )
        )

    for key, label in (
        ("ag", "最大力塑性延伸率 A_g"),
        ("agt", "最大力总延伸率 A_gt"),
        ("at", "断裂总延伸率 A_t"),
    ):
        vals = _vals(key)
        if vals and min(vals) < 0.0:
            bad_v = min(vals)
            errors.append(
                PhysicsFinding(
                    code=f"{key}_negative",
                    rule="rule_2_plasticity_bounds",
                    severity="error",
                    message=f"规则 2：{label} 必须满足 >= 0，实际为 {bad_v:.6g}",
                    details={f"{key}_ratio": bad_v},
                )
            )

    ag_vals = _vals("ag")
    if ag_vals and a_vals:
        ag_hi, a_lo = max(ag_vals), min(a_vals)
        if ag_hi > a_lo + RATIO_ORDER_TOL:
            errors.append(
                PhysicsFinding(
                    code="ag_exceeds_a",
                    rule="rule_2_plasticity_order",
                    severity="error",
                    message=(
                        f"规则 2：塑对塑同口径下必须满足 A_g <= A，"
                        f"实际 A_g={ag_hi:.6g} > A={a_lo:.6g}"
                    ),
                    details={"ag_ratio": ag_hi, "a_ratio": a_lo},
                )
            )

    agt_vals = _vals("agt")
    at_vals = _vals("at")
    if agt_vals and at_vals:
        agt_hi, at_lo = max(agt_vals), min(at_vals)
        if agt_hi > at_lo + RATIO_ORDER_TOL:
            errors.append(
                PhysicsFinding(
                    code="agt_exceeds_at",
                    rule="rule_2_plasticity_order",
                    severity="error",
                    message=(
                        f"规则 2：总对总同口径下必须满足 A_gt <= A_t，"
                        f"实际 A_gt={agt_hi:.6g} > A_t={at_lo:.6g}"
                    ),
                    details={"agt_ratio": agt_hi, "at_ratio": at_lo},
                )
            )

    # 规则 5（标量侧）：非标距模量优先跳过；真实标距显式单位下逐对评估最严格边界
    if not _scalar_modulus_is_non_gauge(reported_metrics, process_params):
        sigma_candidates = [v for v in (rp02_vals or rel_vals) if v > 0.0]
        modulus_candidates = [v for v in _vals("youngs_modulus") if v > 0.0]
        if sigma_candidates and modulus_candidates:
            extreme_hit: tuple[float, float, YieldToModulusEvaluation] | None = None
            soft_hit: tuple[float, float, YieldToModulusEvaluation] | None = None
            for sy in sigma_candidates:
                for mod in modulus_candidates:
                    ym = evaluate_yield_to_modulus(sy, mod, material_class=material_class)
                    if ym.status == "extreme_unit_mismatch" and extreme_hit is None:
                        extreme_hit = (sy, mod, ym)
                    elif ym.status == "out_of_material_window" and soft_hit is None:
                        soft_hit = (sy, mod, ym)
            if extreme_hit is not None:
                sy, mod, ym = extreme_hit
                details: dict[str, Any] = {
                    "yield_strength_mpa": sy,
                    "youngs_modulus_mpa": mod,
                    "ratio": ym.ratio,
                    "material_class": material_class,
                }
                if ym.expected_window is not None:
                    details["expected_window"] = list(ym.expected_window)
                errors.append(
                    PhysicsFinding(
                        code="yield_to_modulus_unit_mismatch",
                        rule="rule_5_yield_to_modulus",
                        severity="error",
                        message=ym.message,
                        details=details,
                    )
                )
            elif soft_hit is not None:
                sy, mod, ym = soft_hit
                details = {
                    "yield_strength_mpa": sy,
                    "youngs_modulus_mpa": mod,
                    "ratio": ym.ratio,
                    "material_class": material_class,
                }
                if ym.expected_window is not None:
                    details["expected_window"] = list(ym.expected_window)
                warnings.append(
                    PhysicsFinding(
                        code="yield_to_modulus_out_of_window",
                        rule="rule_5_yield_to_modulus_soft",
                        severity="warning",
                        message=ym.message,
                        details=details,
                    )
                )

    return ScalarPhysicsReport(
        errors=tuple(errors),
        warnings=tuple(warnings),
        parsed_metrics=parsed,
    )


def validate_engineering_static_toughness(
    toughness_mj_m3: float,
    peak_stress_mpa: float,
    strain_span: float,
    *,
    rel_tol: float = TOUGHNESS_UPPER_REL_TOL,
) -> None:
    """规则 3：校验工程曲线静力韧度满足 0 < U_T <= R_m * delta_eps * (1 + 1e-6)."""
    u_t = _finite_number(toughness_mj_m3, field_name="static_toughness_mj_m3")
    rm = _finite_number(peak_stress_mpa, field_name="peak_stress_mpa")
    span = _finite_number(strain_span, field_name="strain_span")
    if rm <= 0.0:
        raise ValueError(f"规则 3：计算静力韧度上界要求工程峰值应力 R_m > 0，实际为 {rm}")
    if span <= 0.0:
        raise ValueError(f"规则 3：计算静力韧度上界要求有效应变跨度 delta_eps > 0，实际为 {span}")
    upper = rm * span * (1.0 + rel_tol)
    if u_t <= 0.0 or u_t > upper:
        raise ValueError(
            f"规则 3：工程曲线静力韧度 U_T = {u_t:.6g} MJ/m^3 越出数学边界 "
            f"(0, {rm * span:.6g} * (1 + {rel_tol:g})]"
        )


def _integrate_forward_strain_energy(
    eps_vals: Sequence[float],
    sig_clamped: Sequence[float],
) -> tuple[float, int]:
    """沿前进单调应变前沿做非负钳零梯形积分（支持同应变跌零与重载交点插值）."""
    prev_eps = eps_vals[0]
    prev_sig = sig_clamped[0]
    high_eps = prev_eps
    area = 0.0
    skipped = 0
    for eps, sig in zip(eps_vals[1:], sig_clamped[1:], strict=True):
        if eps > high_eps:
            if prev_eps < high_eps:
                t = (high_eps - prev_eps) / (eps - prev_eps)
                start_sig = prev_sig + t * (sig - prev_sig)
            else:
                start_sig = prev_sig
            area += 0.5 * (start_sig + sig) * (eps - high_eps)
            high_eps = eps
        else:
            skipped += 1
        prev_eps = eps
        prev_sig = sig
    return area, skipped


def _detect_candidate_fracture_collapse_index(
    eps_vals: Sequence[float],
    sig_clamped: Sequence[float],
    rm: float,
    *,
    floor_ratio: float = FRACTURE_COLLAPSE_FLOOR_RATIO,
    reload_reject_ratio: float = FRACTURE_RELOAD_REJECT_RATIO,
) -> int | None:
    """线性 O(N) 定位首个非卸载的峰后候选失载坍塌点（仅作候选信号，需配合独立断裂证据）.

    判定要求：
    1. 仅在应力首次由上方跌入低载区（`sig[i-1] > floor` 且 `sig[i] <= floor`）时检查，
       禁止拿卸载后低载平台上的后续重复点重新冒充断裂；
    2. 失载时不得处于应变回退卸载状态（`eps[i] >= running_max_eps` 且 `eps[i] >= eps[i-1]`）；
    3. 后续所有采样点不得重新加载超过 `reload_reject_ratio * R_m`（逆序预计算后缀最大值，O(N)）。
    """
    n = len(sig_clamped)
    peak_idx = max(range(n), key=lambda i: sig_clamped[i])
    floor_stress = floor_ratio * rm
    reload_limit = reload_reject_ratio * rm

    # suffix_max[i] = max(sig_clamped[i + 1:], default=0.0)
    suffix_max = [0.0] * n
    running_suffix = 0.0
    for i in range(n - 2, -1, -1):
        running_suffix = max(running_suffix, sig_clamped[i + 1])
        suffix_max[i] = running_suffix

    running_max_eps = eps_vals[0]
    for i in range(1, peak_idx + 1):
        running_max_eps = max(running_max_eps, eps_vals[i])

    for i in range(peak_idx + 1, n):
        entering_low_load = sig_clamped[i - 1] > floor_stress and sig_clamped[i] <= floor_stress
        non_unloading = (
            eps_vals[i] >= running_max_eps - PEAK_STRAIN_TOL
            and eps_vals[i] >= eps_vals[i - 1] - PEAK_STRAIN_TOL
        )
        if entering_low_load and non_unloading and suffix_max[i] <= reload_limit:
            return i
        running_max_eps = max(running_max_eps, eps_vals[i])
    return None


def compute_engineering_static_toughness(
    strains: Sequence[float],
    stresses_mpa: Sequence[float],
    *,
    fracture_confirmed: bool = False,
    fracture_floor_ratio: float = FRACTURE_COLLAPSE_FLOOR_RATIO,
) -> StaticToughnessResult:
    """规则 3：计算工程应力-应变曲线区间能量积分与静力韧度 U_T 并强制核验数学上下界.

    口径说明（`forward_strain_trapezoid_clamped_nonneg_stress`）：
    1. 先对断后传感器负向振铃做非负钳零 `sigma_+ = max(sigma_eng, 0)`；
    2. 维护历史最大应变前沿 `high_eps` 与前一点 `(prev_eps, prev_sig)`，同应变垂直跌零不增面积，
       卸载回退跳过，重新越过前沿时按实际重载线段线性插值积分；
    3. 若全记录无有效前进加载面积（`full_area <= 0`，如全程反向卸载），返回能量不可用及明确
       跳过原因 `no_forward_loading_area`，不中止整批导入；否则核验并记录 `recorded_interval_energy_mj_m3`；
    4. 仅在存在**独立断裂证据**（`fracture_confirmed=True`）、峰后非卸载方向首次失载
       （`sigma_+ <= fracture_floor_ratio * R_m` 且后续无明显重载）且断裂前段具备正应变跨度与
       正加载面积时，在确认断裂点截断写入 `toughness_mj_m3`；无独立断裂证据（如恒应变松弛）或
       退化断裂前缀仅保留 `recorded_interval_energy_mj_m3` 并省略 `toughness_mj_m3`。
    """
    if len(strains) != len(stresses_mpa) or len(strains) < 2:
        raise ValueError("计算静力韧度需要长度一致且不少于 2 个点的应变与应力序列")

    eps_vals = [_finite_number(v, field_name="strain") for v in strains]
    sig_clamped = [max(_finite_number(v, field_name="stress_mpa"), 0.0) for v in stresses_mpa]

    rm = max(sig_clamped)
    full_strain_span = max(eps_vals) - min(eps_vals)
    if rm <= 0.0:
        return StaticToughnessResult(
            toughness_mj_m3=None,
            recorded_interval_energy_mj_m3=None,
            upper_bound_mj_m3=None,
            recorded_interval_upper_bound_mj_m3=None,
            peak_stress_clamped_mpa=rm,
            strain_span=full_strain_span,
            recorded_interval_strain_span=full_strain_span,
            skipped_backstep_points=0,
            skip_reason="non_positive_peak_stress",
        )
    if full_strain_span <= 0.0:
        return StaticToughnessResult(
            toughness_mj_m3=None,
            recorded_interval_energy_mj_m3=None,
            upper_bound_mj_m3=None,
            recorded_interval_upper_bound_mj_m3=None,
            peak_stress_clamped_mpa=rm,
            strain_span=full_strain_span,
            recorded_interval_strain_span=full_strain_span,
            skipped_backstep_points=0,
            skip_reason="zero_strain_span",
        )

    full_area, skipped = _integrate_forward_strain_energy(eps_vals, sig_clamped)
    if full_area <= 0.0:
        return StaticToughnessResult(
            toughness_mj_m3=None,
            recorded_interval_energy_mj_m3=None,
            upper_bound_mj_m3=None,
            recorded_interval_upper_bound_mj_m3=None,
            peak_stress_clamped_mpa=rm,
            strain_span=full_strain_span,
            recorded_interval_strain_span=full_strain_span,
            skipped_backstep_points=skipped,
            fracture_drop_observed=False,
            fracture_index=None,
            skip_reason="no_forward_loading_area",
        )
    validate_engineering_static_toughness(full_area, rm, full_strain_span)

    candidate_idx = _detect_candidate_fracture_collapse_index(
        eps_vals, sig_clamped, rm, floor_ratio=fracture_floor_ratio
    )
    if not fracture_confirmed:
        return StaticToughnessResult(
            toughness_mj_m3=None,
            recorded_interval_energy_mj_m3=full_area,
            upper_bound_mj_m3=None,
            recorded_interval_upper_bound_mj_m3=rm * full_strain_span,
            peak_stress_clamped_mpa=rm,
            strain_span=full_strain_span,
            recorded_interval_strain_span=full_strain_span,
            skipped_backstep_points=skipped,
            fracture_drop_observed=candidate_idx is not None,
            fracture_index=candidate_idx,
            skip_reason="fracture_unconfirmed",
        )

    if candidate_idx is not None:
        frac_eps = eps_vals[: candidate_idx + 1]
        frac_sig = sig_clamped[: candidate_idx + 1]
        frac_span = max(frac_eps) - min(frac_eps)
        frac_area, _ = _integrate_forward_strain_energy(frac_eps, frac_sig)
        if frac_span <= 0.0 or frac_area <= 0.0:
            return StaticToughnessResult(
                toughness_mj_m3=None,
                recorded_interval_energy_mj_m3=full_area,
                upper_bound_mj_m3=None,
                recorded_interval_upper_bound_mj_m3=rm * full_strain_span,
                peak_stress_clamped_mpa=rm,
                strain_span=full_strain_span,
                recorded_interval_strain_span=full_strain_span,
                skipped_backstep_points=skipped,
                fracture_drop_observed=True,
                fracture_index=candidate_idx,
                skip_reason="degenerate_pre_fracture_loading_segment",
            )
        # 仅当记录包含接近零载荷/零应变的初始加载起点时才发布完整静力韧度，
        # 防止截头曲线把局部区间积分误报为完整静力韧度（严禁伪造补点）。
        max_init_strain = min(
            INITIAL_ORIGIN_MAX_STRAIN_ABS, INITIAL_ORIGIN_MAX_STRAIN_FRAC * frac_span
        )
        has_initial_origin = (
            abs(frac_eps[0]) <= max_init_strain + PEAK_STRAIN_TOL
            and frac_sig[0] <= INITIAL_ORIGIN_MAX_STRESS_RATIO * rm + STRENGTH_ORDER_TOL_MPA
        )
        if not has_initial_origin:
            return StaticToughnessResult(
                toughness_mj_m3=None,
                recorded_interval_energy_mj_m3=full_area,
                upper_bound_mj_m3=None,
                recorded_interval_upper_bound_mj_m3=rm * full_strain_span,
                peak_stress_clamped_mpa=rm,
                strain_span=full_strain_span,
                recorded_interval_strain_span=full_strain_span,
                skipped_backstep_points=skipped,
                fracture_drop_observed=True,
                fracture_index=candidate_idx,
                skip_reason="missing_initial_loading_origin",
            )
        validate_engineering_static_toughness(frac_area, rm, frac_span)
        return StaticToughnessResult(
            toughness_mj_m3=frac_area,
            recorded_interval_energy_mj_m3=full_area,
            upper_bound_mj_m3=rm * frac_span,
            recorded_interval_upper_bound_mj_m3=rm * full_strain_span,
            peak_stress_clamped_mpa=rm,
            strain_span=frac_span,
            recorded_interval_strain_span=full_strain_span,
            skipped_backstep_points=skipped,
            fracture_drop_observed=True,
            fracture_index=candidate_idx,
            skip_reason=None,
        )

    return StaticToughnessResult(
        toughness_mj_m3=None,
        recorded_interval_energy_mj_m3=full_area,
        upper_bound_mj_m3=None,
        recorded_interval_upper_bound_mj_m3=rm * full_strain_span,
        peak_stress_clamped_mpa=rm,
        strain_span=full_strain_span,
        recorded_interval_strain_span=full_strain_span,
        skipped_backstep_points=skipped,
        fracture_drop_observed=False,
        fracture_index=None,
        skip_reason="no_confirmed_fracture_boundary",
    )


def validate_curve_feature_params_toughness(
    stress_convention: str | StressConvention,
    feature_params: Mapping[str, Any],
    *,
    peak_stress_mpa: float | None = None,
    strain_method: str | StrainMethod | None = None,
) -> list[str]:
    """规则 3：校验已落盘或待入库 `feature_params` 中的工程静力韧度/区间积分字段合法性.

    - 无论何种应力口径，只要声明 `static_toughness_mj_m3`，必须满足纯标距应变（`dic_2d`/`extensometer`），
      且不可显式为 `null` 或与未确认断裂标记冲突；
    - 工程数学上界仅适用于 `engineering` 口径（`true` / `load_only` / `unknown` 绝不误套工程上界）；
    - 未包含 `static_toughness_mj_m3` 与 `recorded_interval_energy_mj_m3`（历史记录）不误报；
    - 当曲线记录本身具有 `peak_stress_mpa` 时以曲线列为准，并核对 JSON 内冗余峰值不得冲突。
    """
    has_ut = "static_toughness_mj_m3" in feature_params
    has_interval = "recorded_interval_energy_mj_m3" in feature_params
    if not (has_ut or has_interval):
        return []

    if has_ut and feature_params["static_toughness_mj_m3"] is None:
        return ["规则 3：static_toughness_mj_m3 不可显式为空值 (null)"]
    if has_ut and strain_method is not None and str(strain_method) not in GAUGE_STRAIN_METHODS:
        return [
            (
                f"规则 3：非纯标距应变通道（strain_method={strain_method!r}）禁止落盘材料静力韧度 "
                "static_toughness_mj_m3，仅允许保留表观/区间能量"
            )
        ]
    if has_ut:
        for flag_key in ("specimen_fracture_confirmed", "fracture_confirmed"):
            if flag_key in feature_params and feature_params[flag_key] is not True:
                return [
                    (
                        f"规则 3：{flag_key}={feature_params[flag_key]!r} 表示未确认断裂，"
                        "禁止落盘材料静力韧度 static_toughness_mj_m3"
                    )
                ]

    if str(stress_convention) != StressConvention.ENGINEERING:
        return []
    if has_interval and feature_params["recorded_interval_energy_mj_m3"] is None:
        return ["规则 3：recorded_interval_energy_mj_m3 不可显式为空值 (null)"]

    if peak_stress_mpa is None:
        return ["规则 3：声明工程能量/静力韧度字段时曲线列 peak_stress_mpa 不可为空"]

    has_json_peak = "static_toughness_peak_stress_clamped_mpa" in feature_params
    raw_json_peak = feature_params.get("static_toughness_peak_stress_clamped_mpa")
    if has_json_peak and raw_json_peak is None:
        return ["规则 3：static_toughness_peak_stress_clamped_mpa 不可显式为空值 (null)"]

    errors: list[str] = []
    try:
        rm = max(_finite_number(peak_stress_mpa, field_name="peak_stress_mpa"), 0.0)
        if has_json_peak:
            json_rm = _finite_number(
                raw_json_peak, field_name="static_toughness_peak_stress_clamped_mpa"
            )
            if abs(json_rm - rm) > max(1e-9, TOUGHNESS_UPPER_REL_TOL * max(1.0, rm)):
                errors.append(
                    f"规则 3：feature_params 中的 static_toughness_peak_stress_clamped_mpa ({json_rm:.6g}) "
                    f"与曲线列 peak_stress_mpa ({rm:.6g}) 冲突"
                )

        if has_ut:
            raw_ut_span = feature_params.get("static_toughness_strain_span")
            if raw_ut_span is None:
                errors.append("规则 3：声明 static_toughness_mj_m3 时必须提供非空 static_toughness_strain_span")
            else:
                ut_span = _finite_number(raw_ut_span, field_name="static_toughness_strain_span")
                u_t = _finite_number(
                    feature_params["static_toughness_mj_m3"], field_name="static_toughness_mj_m3"
                )
                validate_engineering_static_toughness(u_t, rm, ut_span)
                if "static_toughness_upper_bound_mj_m3" in feature_params:
                    raw_upper = feature_params["static_toughness_upper_bound_mj_m3"]
                    if raw_upper is None:
                        errors.append("规则 3：static_toughness_upper_bound_mj_m3 不可显式为空值 (null)")
                    else:
                        upper = _finite_number(raw_upper, field_name="static_toughness_upper_bound_mj_m3")
                        expected = rm * ut_span
                        if abs(upper - expected) > max(1e-9, TOUGHNESS_UPPER_REL_TOL * expected):
                            errors.append(
                                f"规则 3：static_toughness_upper_bound_mj_m3 ({upper:.6g}) 与 "
                                f"R_m * delta_eps ({expected:.6g}) 不一致"
                            )

        if has_interval:
            uses_legacy_span = "recorded_interval_strain_span" not in feature_params
            raw_int_span = (
                feature_params.get("static_toughness_strain_span")
                if uses_legacy_span
                else feature_params["recorded_interval_strain_span"]
            )
            if raw_int_span is None:
                errors.append(
                    "规则 3：声明 recorded_interval_energy_mj_m3 时必须提供非空应变跨度"
                )
            else:
                int_span = _finite_number(raw_int_span, field_name="recorded_interval_strain_span")
                energy = _finite_number(
                    feature_params["recorded_interval_energy_mj_m3"],
                    field_name="recorded_interval_energy_mj_m3",
                )
                validate_engineering_static_toughness(energy, rm, int_span)
                if "recorded_interval_upper_bound_mj_m3" in feature_params:
                    upper_key = "recorded_interval_upper_bound_mj_m3"
                elif uses_legacy_span and not has_ut and "static_toughness_upper_bound_mj_m3" in feature_params:
                    upper_key = "static_toughness_upper_bound_mj_m3"
                else:
                    upper_key = None
                if upper_key is not None:
                    raw_int_upper = feature_params[upper_key]
                    if raw_int_upper is None:
                        errors.append(f"规则 3：{upper_key} 不可显式为空值 (null)")
                    else:
                        int_upper = _finite_number(raw_int_upper, field_name=upper_key)
                        expected_int = rm * int_span
                        if abs(int_upper - expected_int) > max(
                            1e-9, TOUGHNESS_UPPER_REL_TOL * expected_int
                        ):
                            errors.append(
                                f"规则 3：{upper_key} ({int_upper:.6g}) 与 "
                                f"R_m * delta_eps ({expected_int:.6g}) 不一致"
                            )
    except (ValueError, TypeError) as exc:
        errors.append(str(exc))
    return errors


def _detect_necking_peak(
    strains: list[float],
    stresses: list[float],
    loads: list[float] | None = None,
) -> tuple[int, float]:
    """返回颈缩起始边界（同时存在载荷与应力时取两者峰值中更严格者，绝不越过最大力点）."""
    stress_peak_idx = max(range(len(stresses)), key=lambda i: stresses[i])
    if loads is None:
        return stress_peak_idx, strains[stress_peak_idx]
    load_peak_idx = max(range(len(loads)), key=lambda i: loads[i])
    effective_peak_idx = min(stress_peak_idx, load_peak_idx)
    effective_peak_strain = min(strains[stress_peak_idx], strains[load_peak_idx])
    return effective_peak_idx, effective_peak_strain


def _validate_pre_necking_series(
    engineering_strain: Sequence[float],
    engineering_stress_mpa: Sequence[float],
    *,
    loads_n: Sequence[float] | None = None,
    peak_strain: float | None = None,
) -> tuple[list[float], list[float], int, float]:
    """校验工程应变-应力序列是否满足预颈缩换算的数值域、最大力峰点与应变上限约束."""
    if len(engineering_strain) != len(engineering_stress_mpa) or not engineering_strain:
        raise ValueError("规则 4：工程应变与工程应力序列必须非空且长度一致")
    if loads_n is not None and len(loads_n) != len(engineering_strain):
        raise ValueError("规则 4：载荷序列长度必须与工程应变/应力一致")

    strains = [_finite_number(v, field_name="engineering_strain") for v in engineering_strain]
    stresses = [_finite_number(v, field_name="engineering_stress_mpa") for v in engineering_stress_mpa]
    loads = (
        [_finite_number(v, field_name="loads_n") for v in loads_n] if loads_n is not None else None
    )

    for idx, eps in enumerate(strains):
        if eps <= -1.0:
            raise ValueError(
                f"规则 4：第 {idx} 点工程应变 {eps} <= -1，违反 ln(1 + epsilon) 定义域"
            )

    peak_idx, detected_peak_strain = _detect_necking_peak(strains, stresses, loads)

    cap_strain = detected_peak_strain
    if peak_strain is not None:
        explicit_peak = _finite_number(peak_strain, field_name="peak_strain")
        if explicit_peak <= -1.0:
            raise ValueError(f"规则 4：peak_strain 必须大于 -1，实际为 {explicit_peak}")
        # 显式传入的 peak_strain 只能收紧上限，绝不能放宽曲线自身的最大力点上限。
        cap_strain = min(detected_peak_strain, explicit_peak)

    has_post_peak_points = peak_idx < len(strains) - 1
    exceeds_cap = any(e > cap_strain + PEAK_STRAIN_TOL for e in strains)
    if has_post_peak_points or exceeds_cap:
        raise ValueError(
            f"规则 4：输入包含越过颈缩起始点（peak_index={peak_idx}, "
            f"epsilon_peak={cap_strain:.6g}）的数据点；超过最大力点后体积守恒换算失效"
        )
    return strains, stresses, peak_idx, cap_strain


def assess_true_stress_conversion_eligibility(
    stress_convention: str | StressConvention,
    material_class: str | None,
    *,
    strain_method: str | StrainMethod,
    has_strain: bool,
    has_stress: bool,
    strains: Sequence[float] | None = None,
    stresses: Sequence[float] | None = None,
    loads_n: Sequence[float] | None = None,
) -> tuple[bool, str, dict[str, Any]]:
    """规则 4：复用纯标距白名单、最大力峰点与应变上限守卫评估真应力换算适用性."""
    conv = str(stress_convention)
    if conv != StressConvention.ENGINEERING:
        return (False, f"requires_engineering_stress_convention:{conv}", {})
    if not is_dense_metal_label(material_class):
        return (False, f"requires_dense_metal_material_class:{material_class or 'unknown'}", {})
    sm = str(strain_method)
    if sm not in GAUGE_STRAIN_METHODS:
        return (False, f"requires_gauge_strain_method:{sm}", {})
    if not (has_strain and has_stress):
        return (False, "missing_strain_or_stress_channel", {})
    if strains is not None and stresses is not None:
        if len(strains) != len(stresses) or not strains:
            return (False, "invalid_strain_stress_length", {})
        if loads_n is not None and len(loads_n) != len(strains):
            return (False, "invalid_load_channel_length", {})
        try:
            eps_vals = [_finite_number(v, field_name="strain") for v in strains]
            sig_vals = [_finite_number(v, field_name="stress_mpa") for v in stresses]
            load_vals = (
                [_finite_number(v, field_name="load_n") for v in loads_n]
                if loads_n is not None
                else None
            )
        except (ValueError, TypeError):
            return (False, "non_finite_strain_or_stress", {})
        if any(e <= -1.0 for e in eps_vals):
            return (False, "invalid_strain_at_or_below_minus_one", {})
        peak_idx, effective_peak_strain = _detect_necking_peak(eps_vals, sig_vals, load_vals)
        prefix_eps = eps_vals[: peak_idx + 1]
        prefix_sig = sig_vals[: peak_idx + 1]
        prefix_loads = load_vals[: peak_idx + 1] if load_vals is not None else None
        try:
            _, _, _, cap_strain = _validate_pre_necking_series(
                prefix_eps,
                prefix_sig,
                loads_n=prefix_loads,
                peak_strain=effective_peak_strain,
            )
        except ValueError:
            return (False, "pre_necking_strain_exceeds_peak_strain", {})
        boundary = {
            "true_stress_conversion_pre_necking_end_index": peak_idx,
            "true_stress_conversion_max_strain": cap_strain,
        }
        if peak_idx == len(sig_vals) - 1:
            return (True, "eligible_full_curve_pre_necking", boundary)
        return (True, "eligible_pre_necking_prefix_up_to_peak_index", boundary)
    return (True, "eligible_pre_necking_up_to_peak_strain", {})


def convert_engineering_to_true_pre_necking(
    engineering_strain: Sequence[float],
    engineering_stress_mpa: Sequence[float],
    *,
    stress_convention: str | StressConvention,
    material_class: str,
    strain_method: str | StrainMethod = StrainMethod.UNKNOWN,
    loads_n: Sequence[float] | None = None,
    peak_strain: float | None = None,
) -> TrueStressStrainResult:
    """规则 4：致密金属预颈缩区工程应力-应变 -> 真应力-真应变换算守卫函数.

    严格守住 Dieter / Callister 教材与本仓库应变来源四道前置条件：
    1. 仅允许 `stress_convention == 'engineering'`；
    2. 仅允许致密金属（精确匹配 `material_class == '金属'`），显式拒绝高分子、复材、陶瓷及其他标签；
    3. 仅允许纯标距应变测量通道（`dic_2d` / `extensometer`），拒绝横梁位移、未知与混合通道；
    4. 强制限制在最大力点/颈缩起始点之前（`epsilon <= epsilon_peak`，提供 `loads_n` 时受载荷峰值与
       应力峰值双重收紧，显式 `peak_strain` 只能收紧不得放宽）；对越界或 `epsilon <= -1` 抛 `ValueError`。
    """
    conv = str(stress_convention)
    if conv != StressConvention.ENGINEERING:
        raise ValueError(
            f"规则 4：预颈缩真应力换算仅允许 engineering 口径，当前 stress_convention={conv!r}"
        )
    if not is_dense_metal_label(material_class):
        raise ValueError(
            f"规则 4：体积守恒预颈缩真应力换算仅适用于致密金属（material_class='金属'），"
            f"当前 material_class={material_class!r}（高分子银纹/空洞、复材与陶瓷不满足体积不变假设）"
        )
    sm = str(strain_method)
    if sm not in GAUGE_STRAIN_METHODS:
        raise ValueError(
            f"规则 4：预颈缩真应力-真应变换算仅允许纯标距应变测量（dic_2d 或 extensometer），"
            f"当前 strain_method={sm!r}（横梁位移/未知/混合通道含机架柔度，禁止冒充标距真应变）"
        )
    strains, stresses, peak_idx, cap_strain = _validate_pre_necking_series(
        engineering_strain,
        engineering_stress_mpa,
        loads_n=loads_n,
        peak_strain=peak_strain,
    )

    true_strain = tuple(math.log1p(e) for e in strains)
    true_stress = tuple(s * (1.0 + e) for e, s in zip(strains, stresses, strict=True))
    return TrueStressStrainResult(
        true_strain=true_strain,
        true_stress_mpa=true_stress,
        peak_index=peak_idx,
        peak_strain=cap_strain,
        peak_engineering_stress_mpa=stresses[peak_idx],
    )
