"""经公开标准与力学教材核验的单调拉伸物理语义校验与换算纯函数模块.

依据 ISO 6892-1 / ASTM E8、ISO 527-1/-2 / ASTM D638、Dieter《Mechanical Metallurgy》与
Callister《Materials Science and Engineering》提供 5 项共享纯函数能力，供 Pydantic 契约、
曲线特征提取器与 `tkb audit` 只读账本核验单一真源复用（零第三方数值依赖，不依赖 numpy）：

1. 规则 1（工程口径强度序关系）：$R_{p0.2} / \\sigma_y \\le R_m$、$R_{eL} \\le R_{eH}$；
   脆性无屈服合法、禁止拿 $\\sigma_y$ 与断裂应力 $\\sigma_b$ 比较、$R_{eH} > R_m$ 仅作软提示。
2. 规则 2（塑性指标几何界与同口径序关系）：$0 \\le Z < 1$、塑对塑 $0 \\le A_g \\le A$、
   总对总 $0 \\le A_{gt} \\le A_t$、$A > 0$；严禁跨口径比较 $A_{gt}$ 与 $A$。
3. 规则 3（工程曲线静力韧度 $U_T$ 数学边界）：仅限 `stress_convention == 'engineering'`，
   对断后负向振铃钳零并沿前进单调应变包络梯形积分，强制 $0 < U_T \\le R_m \\cdot \\Delta\\varepsilon (1 + 10^{-6})$。
4. 规则 4（预颈缩真应力-真应变换算守卫）：严格守住 `stress_convention == 'engineering'`、
   致密金属（`material_class == '金属'`）与 $\\varepsilon \\le \\varepsilon_{\\text{peak}}$ 三道前提。
5. 规则 5（$\\sigma_y / E$ 弹性极限应变数量级探针）：按材料大类分流合理窗，并捕获高危单位错位
   （比值 $> 0.5$ 或 $< 10^{-5}$）；曲线侧对横梁位移表观斜率严格跳过。
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from tensile_kb.domain.enums import StressConvention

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
    """工程应力-应变曲线静力韧度 U_T 计算结果."""

    toughness_mj_m3: float | None
    upper_bound_mj_m3: float | None
    peak_stress_clamped_mpa: float
    strain_span: float
    skipped_backstep_points: int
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
    truncated: bool


def normalize_material_class(material_class: str | None) -> str | None:
    """将材料大类标签规范化为 金属 / 高分子 / 复材 / 陶瓷；未识别返回 None."""
    if not material_class:
        return None
    return _MATERIAL_CLASS_ALIASES.get(material_class.strip().lower())


def _finite_number(value: Any, *, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{field_name} 必须为有限实数，实际收到 {value!r}")
    num = float(value)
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
) -> ScalarPhysicsReport:
    """规则 1、2 与规则 5（标量表侧）：核验 `reported_metrics` 的物理语义一致性.

    - 未知键或无明确单位后缀的键保守跳过，不猜测单位；
    - 脆性材料缺失屈服强度（或显式为 None）完全合法；
    - 高分子屈服应力 sigma_y 绝不与断裂应力 sigma_b 比较；
    - 延伸率仅在同口径下比较（塑对塑 A_g <= A、总对总 A_gt <= A_t），严禁比较 A_gt 与 A。
    """
    errors: list[PhysicsFinding] = []
    warnings: list[PhysicsFinding] = []
    parsed: dict[str, float] = {}
    parsed_sources: dict[str, str] = {}

    for raw_key, raw_value in reported_metrics.items():
        if not isinstance(raw_key, str):
            continue
        resolved = _resolve_scalar_metric_key(raw_key)
        if resolved is None:
            continue
        if raw_value is None:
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
        if canonical in parsed:
            prev = parsed[canonical]
            tol = DUPLICATE_METRIC_REL_TOL * max(1.0, abs(prev), abs(scaled))
            if abs(prev - scaled) > tol:
                errors.append(
                    PhysicsFinding(
                        code="duplicate_metric_conflict",
                        rule="scalar_consistency",
                        severity="error",
                        message=(
                            f"同义标量指标冲突：{parsed_sources[canonical]}={prev:.6g} 与 "
                            f"{raw_key}={scaled:.6g}（统一换算后不一致）"
                        ),
                        details={
                            "canonical": canonical,
                            "keys": [parsed_sources[canonical], raw_key],
                        },
                    )
                )
                continue
        parsed[canonical] = scaled
        parsed_sources[canonical] = raw_key

    # 基础正性校验（应力与模量必须为正）
    for field_key, label in (
        ("tensile_strength", "工程抗拉强度 R_m / sigma_m"),
        ("yield_strength", "屈服强度 R_p0.2 / sigma_y"),
        ("lower_yield_strength", "下屈服强度 R_eL"),
        ("upper_yield_strength", "上屈服强度 R_eH"),
        ("youngs_modulus", "弹性模量 E"),
    ):
        val = parsed.get(field_key)
        if val is not None and val <= 0.0:
            errors.append(
                PhysicsFinding(
                    code=f"non_positive_{field_key}",
                    rule="rule_1_strength_bounds",
                    severity="error",
                    message=f"规则 1：{label} 必须为正数，实际为 {val:.6g} MPa",
                    details={"field": field_key, "value_mpa": val},
                )
            )

    # 规则 1：工程口径强度序关系
    rp02 = parsed.get("yield_strength")
    rm = parsed.get("tensile_strength")
    if rp02 is not None and rm is not None and rp02 > rm + STRENGTH_ORDER_TOL_MPA:
        errors.append(
            PhysicsFinding(
                code="yield_exceeds_tensile_strength",
                rule="rule_1_strength_order",
                severity="error",
                message=(
                    f"规则 1：工程口径下屈服强度 ({rp02:.6g} MPa) 不得超过抗拉强度 ({rm:.6g} MPa)"
                ),
                details={"yield_strength_mpa": rp02, "tensile_strength_mpa": rm},
            )
        )

    rel = parsed.get("lower_yield_strength")
    reh = parsed.get("upper_yield_strength")
    if rel is not None and reh is not None and rel > reh + STRENGTH_ORDER_TOL_MPA:
        errors.append(
            PhysicsFinding(
                code="lower_yield_exceeds_upper_yield",
                rule="rule_1_strength_order",
                severity="error",
                message=(
                    f"规则 1：下屈服强度 R_eL ({rel:.6g} MPa) 不得超过上屈服强度 R_eH ({reh:.6g} MPa)"
                ),
                details={"lower_yield_strength_mpa": rel, "upper_yield_strength_mpa": reh},
            )
        )

    if reh is not None and rm is not None and reh > rm + STRENGTH_ORDER_TOL_MPA:
        warnings.append(
            PhysicsFinding(
                code="upper_yield_exceeds_tensile_strength",
                rule="rule_1_strength_order_soft",
                severity="warning",
                message=(
                    f"规则 1 软提示：上屈服强度 R_eH ({reh:.6g} MPa) 高于抗拉强度 R_m ({rm:.6g} MPa)，"
                    "请核实是否属于强上屈服峰情形"
                ),
                details={"upper_yield_strength_mpa": reh, "tensile_strength_mpa": rm},
            )
        )

    # 规则 2：塑性指标几何界与同口径序关系
    z = parsed.get("reduction_of_area")
    if z is not None and (z < 0.0 or z >= 1.0):
        errors.append(
            PhysicsFinding(
                code="reduction_of_area_out_of_bounds",
                rule="rule_2_plasticity_bounds",
                severity="error",
                message=(
                    f"规则 2：断面收缩率 Z 必须满足 0 <= Z < 1 (0% <= Z < 100%)，实际为 {z:.6g}"
                ),
                details={"reduction_of_area_ratio": z},
            )
        )

    a_val = parsed.get("a")
    if a_val is not None and a_val <= 0.0:
        errors.append(
            PhysicsFinding(
                code="elongation_after_fracture_non_positive",
                rule="rule_2_plasticity_bounds",
                severity="error",
                message=f"规则 2：已断裂标量记录的断后伸长率 A 必须满足 A > 0，实际为 {a_val:.6g}",
                details={"a_ratio": a_val},
            )
        )

    for key, label in (
        ("ag", "最大力塑性延伸率 A_g"),
        ("agt", "最大力总延伸率 A_gt"),
        ("at", "断裂总延伸率 A_t"),
    ):
        val = parsed.get(key)
        if val is not None and val < 0.0:
            errors.append(
                PhysicsFinding(
                    code=f"{key}_negative",
                    rule="rule_2_plasticity_bounds",
                    severity="error",
                    message=f"规则 2：{label} 必须满足 >= 0，实际为 {val:.6g}",
                    details={f"{key}_ratio": val},
                )
            )

    ag = parsed.get("ag")
    if ag is not None and a_val is not None and ag > a_val + RATIO_ORDER_TOL:
        errors.append(
            PhysicsFinding(
                code="ag_exceeds_a",
                rule="rule_2_plasticity_order",
                severity="error",
                message=(
                    f"规则 2：塑对塑同口径下必须满足 A_g <= A，"
                    f"实际 A_g={ag:.6g} > A={a_val:.6g}"
                ),
                details={"ag_ratio": ag, "a_ratio": a_val},
            )
        )

    agt = parsed.get("agt")
    at_val = parsed.get("at")
    if agt is not None and at_val is not None and agt > at_val + RATIO_ORDER_TOL:
        errors.append(
            PhysicsFinding(
                code="agt_exceeds_at",
                rule="rule_2_plasticity_order",
                severity="error",
                message=(
                    f"规则 2：总对总同口径下必须满足 A_gt <= A_t，"
                    f"实际 A_gt={agt:.6g} > A_t={at_val:.6g}"
                ),
                details={"agt_ratio": agt, "at_ratio": at_val},
            )
        )

    # 规则 5（标量侧）：同量纲显式单位下的 sigma_y / E 校验
    sigma_y = rp02 if rp02 is not None else rel
    modulus = parsed.get("youngs_modulus")
    if sigma_y is not None and sigma_y > 0.0 and modulus is not None and modulus > 0.0:
        ym = evaluate_yield_to_modulus(sigma_y, modulus, material_class=material_class)
        details: dict[str, Any] = {
            "yield_strength_mpa": sigma_y,
            "youngs_modulus_mpa": modulus,
            "ratio": ym.ratio,
            "material_class": material_class,
        }
        if ym.expected_window is not None:
            details["expected_window"] = list(ym.expected_window)
        if ym.status == "extreme_unit_mismatch":
            errors.append(
                PhysicsFinding(
                    code="yield_to_modulus_unit_mismatch",
                    rule="rule_5_yield_to_modulus",
                    severity="error",
                    message=ym.message,
                    details=details,
                )
            )
        elif ym.status == "out_of_material_window":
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


def compute_engineering_static_toughness(
    strains: Sequence[float],
    stresses_mpa: Sequence[float],
) -> StaticToughnessResult:
    """规则 3：计算工程应力-应变曲线静力韧度 U_T 并强制核验数学上下界.

    口径说明（`forward_strain_trapezoid_clamped_nonneg_stress`）：
    1. 先对断后传感器负向振铃做非负钳零 `sigma_+ = max(sigma_eng, 0)`；
    2. 维护历史最大应变前沿 `high_eps`，仅在应变严格前进（`eps > high_eps`）时累加梯形面积，
       避免卸载回退段或微小传感器回跳引入虚假负面积或重复计入同一应变区间；
    3. 当 `R_m = max(sigma_+) > 0` 且 `delta_eps = max(eps) - min(eps) > 0` 时，
       强制核验 `0 < U_T <= R_m * delta_eps * (1 + 1e-6)`。
    """
    if len(strains) != len(stresses_mpa) or len(strains) < 2:
        raise ValueError("计算静力韧度需要长度一致且不少于 2 个点的应变与应力序列")

    eps_vals = [_finite_number(v, field_name="strain") for v in strains]
    sig_clamped = [max(_finite_number(v, field_name="stress_mpa"), 0.0) for v in stresses_mpa]

    rm = max(sig_clamped)
    strain_span = max(eps_vals) - min(eps_vals)
    if rm <= 0.0:
        return StaticToughnessResult(
            toughness_mj_m3=None,
            upper_bound_mj_m3=None,
            peak_stress_clamped_mpa=rm,
            strain_span=strain_span,
            skipped_backstep_points=0,
            skip_reason="non_positive_peak_stress",
        )
    if strain_span <= 0.0:
        return StaticToughnessResult(
            toughness_mj_m3=None,
            upper_bound_mj_m3=None,
            peak_stress_clamped_mpa=rm,
            strain_span=strain_span,
            skipped_backstep_points=0,
            skip_reason="zero_strain_span",
        )

    high_eps = eps_vals[0]
    high_sig = sig_clamped[0]
    area = 0.0
    skipped = 0
    for eps, sig in zip(eps_vals[1:], sig_clamped[1:], strict=True):
        if eps > high_eps:
            area += 0.5 * (high_sig + sig) * (eps - high_eps)
            high_eps = eps
            high_sig = sig
        else:
            skipped += 1

    validate_engineering_static_toughness(area, rm, strain_span)
    return StaticToughnessResult(
        toughness_mj_m3=area,
        upper_bound_mj_m3=rm * strain_span,
        peak_stress_clamped_mpa=rm,
        strain_span=strain_span,
        skipped_backstep_points=skipped,
    )


def validate_curve_feature_params_toughness(
    stress_convention: str | StressConvention,
    feature_params: Mapping[str, Any],
    *,
    peak_stress_mpa: float | None = None,
) -> list[str]:
    """规则 3：校验已落盘或待入库 `feature_params` 中的工程静力韧度字段合法性.

    - 非 `engineering` 口径（`true` / `load_only` / `unknown`）直接放行，绝不误套工程上界；
    - 未包含 `static_toughness_mj_m3`（如历史记录）不误报；
    - 一旦包含 `static_toughness_mj_m3`，必须可核验且满足 `0 < U_T <= R_m * delta_eps * (1 + 1e-6)`。
    """
    if str(stress_convention) != StressConvention.ENGINEERING:
        return []
    if "static_toughness_mj_m3" not in feature_params or feature_params["static_toughness_mj_m3"] is None:
        return []

    errors: list[str] = []
    raw_ut = feature_params["static_toughness_mj_m3"]
    raw_peak = feature_params.get("static_toughness_peak_stress_clamped_mpa")
    if raw_peak is None:
        raw_peak = peak_stress_mpa
    raw_span = feature_params.get("static_toughness_strain_span")
    raw_upper = feature_params.get("static_toughness_upper_bound_mj_m3")

    if raw_peak is None or raw_span is None:
        return [
            (
                "规则 3：声明 static_toughness_mj_m3 时必须同时提供 "
                "static_toughness_strain_span 与峰值应力"
                "（static_toughness_peak_stress_clamped_mpa 或 peak_stress_mpa）"
            )
        ]

    try:
        u_t = _finite_number(raw_ut, field_name="static_toughness_mj_m3")
        rm = _finite_number(raw_peak, field_name="static_toughness_peak_stress_clamped_mpa")
        span = _finite_number(raw_span, field_name="static_toughness_strain_span")
        validate_engineering_static_toughness(u_t, rm, span)
        if raw_upper is not None:
            upper = _finite_number(raw_upper, field_name="static_toughness_upper_bound_mj_m3")
            expected = rm * span
            if abs(upper - expected) > max(1e-9, TOUGHNESS_UPPER_REL_TOL * expected):
                errors.append(
                    f"规则 3：static_toughness_upper_bound_mj_m3 ({upper:.6g}) 与 "
                    f"R_m * delta_eps ({expected:.6g}) 不一致"
                )
    except (ValueError, TypeError) as exc:
        errors.append(str(exc))
    return errors


def assess_true_stress_conversion_eligibility(
    stress_convention: str | StressConvention,
    material_class: str | None,
    *,
    has_strain: bool,
    has_stress: bool,
) -> tuple[bool, str]:
    """规则 4：评估曲线是否满足体积守恒预颈缩真应力-真应变换算前提."""
    conv = str(stress_convention)
    if conv != StressConvention.ENGINEERING:
        return (False, f"requires_engineering_stress_convention:{conv}")
    if normalize_material_class(material_class) != "金属":
        return (False, f"requires_dense_metal_material_class:{material_class or 'unknown'}")
    if not (has_strain and has_stress):
        return (False, "missing_strain_or_stress_channel")
    return (True, "eligible_pre_necking_up_to_peak_strain")


def convert_engineering_to_true_pre_necking(
    engineering_strain: Sequence[float],
    engineering_stress_mpa: Sequence[float],
    *,
    stress_convention: str | StressConvention,
    material_class: str,
    peak_strain: float | None = None,
    allow_truncate: bool = False,
) -> TrueStressStrainResult:
    """规则 4：致密金属预颈缩区工程应力-应变 -> 真应力-真应变换算守卫函数.

    严格守住 Dieter / Callister 教材三道前置条件：
    1. 仅允许 `stress_convention == 'engineering'`；
    2. 仅允许致密金属（`material_class == '金属'`），显式拒绝高分子（银纹/空洞不满足体积不变）、复材与陶瓷；
    3. 强制限制在最大力点/颈缩起始点之前（`epsilon <= epsilon_peak`），默认（`allow_truncate=False`）
       对任何越过峰值点或含 `epsilon <= -1` 的输入直接抛出 `ValueError`；显式传 `allow_truncate=True`
       时截断至最大力点并仅换算预颈缩段（仍拒绝含 `epsilon <= -1` 的非法输入）。
    """
    conv = str(stress_convention)
    if conv != StressConvention.ENGINEERING:
        raise ValueError(
            f"规则 4：预颈缩真应力换算仅允许 engineering 口径，当前 stress_convention={conv!r}"
        )
    if normalize_material_class(material_class) != "金属":
        raise ValueError(
            f"规则 4：体积守恒预颈缩真应力换算仅适用于致密金属（material_class='金属'），"
            f"当前 material_class={material_class!r}（高分子银纹/空洞、复材与陶瓷不满足体积不变假设）"
        )
    if len(engineering_strain) != len(engineering_stress_mpa) or not engineering_strain:
        raise ValueError("规则 4：工程应变与工程应力序列必须非空且长度一致")

    strains = [_finite_number(v, field_name="engineering_strain") for v in engineering_strain]
    stresses = [_finite_number(v, field_name="engineering_stress_mpa") for v in engineering_stress_mpa]

    for idx, eps in enumerate(strains):
        if eps <= -1.0:
            raise ValueError(
                f"规则 4：第 {idx} 点工程应变 {eps} <= -1，违反 ln(1 + epsilon) 定义域"
            )

    peak_idx = max(range(len(stresses)), key=lambda i: stresses[i])
    detected_peak_strain = strains[peak_idx]

    cap_strain = detected_peak_strain
    if peak_strain is not None:
        explicit_peak = _finite_number(peak_strain, field_name="peak_strain")
        if explicit_peak <= -1.0:
            raise ValueError(f"规则 4：peak_strain 必须大于 -1，实际为 {explicit_peak}")
        cap_strain = explicit_peak

    has_post_peak_points = peak_idx < len(strains) - 1
    exceeds_cap = any(e > cap_strain + PEAK_STRAIN_TOL for e in strains)
    # 若未显式传 peak_strain，则输入序列不得越过检测到的最大力点（颈缩起始点）；
    # 若显式传 peak_strain，输入序列既不得越过 peak_strain，也不得在检测峰值之后继续卸载颈缩。
    if has_post_peak_points or exceeds_cap:
        if not allow_truncate:
            raise ValueError(
                f"规则 4：输入包含越过颈缩起始点（peak_index={peak_idx}, "
                f"epsilon_peak={cap_strain:.6g}）的数据点；超过最大力点后体积守恒换算失效"
            )
        kept_indices = [
            i for i in range(peak_idx + 1) if strains[i] <= cap_strain + PEAK_STRAIN_TOL
        ]
        if not kept_indices:
            raise ValueError("规则 4：按最大力点截断后无有效预颈缩数据点")
        kept_strains = [strains[i] for i in kept_indices]
        kept_stresses = [stresses[i] for i in kept_indices]
        truncated = True
    else:
        kept_strains = strains
        kept_stresses = stresses
        truncated = False

    true_strain = tuple(math.log1p(e) for e in kept_strains)
    true_stress = tuple(s * (1.0 + e) for e, s in zip(kept_strains, kept_stresses, strict=True))
    return TrueStressStrainResult(
        true_strain=true_strain,
        true_stress_mpa=true_stress,
        peak_index=peak_idx if not truncated else len(kept_strains) - 1,
        peak_strain=cap_strain if peak_strain is not None else detected_peak_strain,
        peak_engineering_stress_mpa=max(kept_stresses),
        truncated=truncated,
    )
