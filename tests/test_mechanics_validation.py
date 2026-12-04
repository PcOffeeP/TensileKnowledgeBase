"""单调拉伸 5 项物理语义校验规则的正反例、物理边界例外、曲线入库与审计回归测试."""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError
from typer.testing import CliRunner

from tensile_kb.audit import run_audit
from tensile_kb.cli import app
from tensile_kb.db.connection import init_database, sqlite_session
from tensile_kb.domain.enums import CurveAutoFlagCode, StrainMethod, StressConvention
from tensile_kb.domain.mechanics import (
    STATIC_TOUGHNESS_METHOD,
    compute_engineering_static_toughness,
    convert_engineering_to_true_pre_necking,
    evaluate_yield_to_modulus,
    validate_engineering_static_toughness,
    validate_scalar_metrics,
)
from tensile_kb.domain.models import CurveRecordContract, ScalarBenchmarkContract

TEMPLATES = Path(__file__).resolve().parents[1] / "config/datasets"
PEEK_CFG = TEMPLATES / "zenodo_15462543_peek_iso527.example.yaml"
METAL_CFG = TEMPLATES / "rule_framework_metal_gbt228_1.yaml"
CERAMIC_CFG = TEMPLATES / "rule_framework_ceramic_astm_c1273.yaml"


def _confirm_spec(rel: str, content: str | bytes, sheet: str | None = None) -> dict:
    raw = content.encode("utf-8") if isinstance(content, str) else content
    spec: dict = {"source_file_rel": rel, "file_sha256": hashlib.sha256(raw).hexdigest()}
    if sheet is not None:
        spec["source_sheet"] = sheet
    return spec


def _make_scalar(reported_metrics: dict, *, material_class: str = "金属") -> ScalarBenchmarkContract:
    return ScalarBenchmarkContract(
        benchmark_id="sb_test",
        dataset_id="ds_test",
        batch_id="b_test",
        source_row_id="row_1",
        material_class=material_class,
        raw_row=dict(reported_metrics),
        process_params={"temperature_c": 23.0},
        reported_metrics=reported_metrics,
    )


def _make_curve_base(**overrides) -> dict:
    base = {
        "curve_id": "curve::r1",
        "record_id": "r1",
        "source_file_rel": "sample.csv",
        "file_sha256": "a" * 64,
        "point_count": 20,
        "stress_convention": StressConvention.ENGINEERING,
        "strain_method": StrainMethod.EXTENSOMETER,
        "peak_stress_mpa": 100.0,
        "strain_at_peak": 0.05,
        "extractor_version": "curve_extract_v2",
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# 规则 1：强度序关系（工程口径）
# ---------------------------------------------------------------------------


def test_rule1_strength_order_positive_negative_and_exceptions() -> None:
    # 金属 R_p0.2 <= R_m 通过（含浮点舍入容差 1e-9）
    _make_scalar({"rp02_mpa": 350.0, "rm_mpa": 520.0}, material_class="金属")
    _make_scalar({"rp02_mpa": 400.0 + 5e-10, "rm_mpa": 400.0}, material_class="金属")
    # 单位换算一致（GPa vs MPa）通过
    _make_scalar({"rp02_gpa": 0.35, "tensile_strength_mpa": 520.0}, material_class="金属")

    # 金属 R_p0.2 > R_m 拦截
    with pytest.raises(ValidationError, match="规则 1"):
        _make_scalar({"rp02_mpa": 550.0, "rm_mpa": 520.0}, material_class="金属")

    # 上下屈服强度 R_eL <= R_eH 通过，R_eL > R_eH 拦截
    _make_scalar({"rel_mpa": 310.0, "reh_mpa": 340.0, "rm_mpa": 450.0}, material_class="金属")
    with pytest.raises(ValidationError, match="R_eL"):
        _make_scalar({"rel_mpa": 360.0, "reh_mpa": 340.0, "rm_mpa": 450.0}, material_class="金属")

    # 脆性复材 / 陶瓷无屈服强度（缺失或 None）完全合法
    _make_scalar({"tensile_strength_mpa": 650.0}, material_class="复材")
    _make_scalar({"yield_strength_mpa": None, "tensile_strength_mpa": 380.0}, material_class="陶瓷")

    # 高分子冷拉/颈缩后 sigma_b < sigma_y 不得误拦
    _make_scalar(
        {"sigma_y_mpa": 95.0, "stress_at_break_mpa": 58.0},
        material_class="高分子",
    )
    _make_scalar(
        {"yield_strength_mpa": 95.0, "tensile_strength_mpa": 98.0, "stress_at_break_mpa": 55.0},
        material_class="高分子",
    )

    # 极少数金属强上屈服峰 R_eH > R_m：不作硬拦截，仅发软提示
    _make_scalar({"rel_mpa": 350.0, "reh_mpa": 420.0, "rm_mpa": 400.0}, material_class="金属")
    rep = validate_scalar_metrics(
        {"rel_mpa": 350.0, "reh_mpa": 420.0, "rm_mpa": 400.0}, material_class="金属"
    )
    assert rep.ok
    assert [w.code for w in rep.warnings] == ["upper_yield_exceeds_tensile_strength"]

    # 同义键顺序无关：任一排列中的超界显式值均被拦截，等价跨单位同义值则通过
    _make_scalar({"rp02_gpa": 0.35, "rp02_mpa": 350.0, "rm_mpa": 500.0}, material_class="金属")
    for ordered_metrics in (
        {"rp02_mpa": 400.0001, "sigma_y_mpa": 400.0, "rm_mpa": 400.0},
        {"sigma_y_mpa": 400.0, "rp02_mpa": 400.0001, "rm_mpa": 400.0},
    ):
        with pytest.raises(ValidationError, match="规则 1"):
            _make_scalar(ordered_metrics, material_class="金属")


# ---------------------------------------------------------------------------
# 规则 2：塑性指标几何界与同口径序关系
# ---------------------------------------------------------------------------


def test_rule2_plasticity_bounds_and_same_convention_ordering() -> None:
    # 正例：0 <= Z < 1、0 <= A_g <= A、0 <= A_gt <= A_t、A > 0
    _make_scalar(
        {
            "reduction_of_area_ratio": 0.0,
            "ag_pct": 0.0,
            "elongation_after_fracture_pct": 12.0,
            "agt_pct": 13.0,
            "at_pct": 15.0,
        },
        material_class="金属",
    )
    _make_scalar(
        {
            "reduction_of_area_pct": 62.5,
            "ag_ratio": 0.10,
            "a_pct": 18.0,  # 跨单位但均有显式后缀，统一换算后 0.10 <= 0.18
        },
        material_class="金属",
    )

    # 物理边界例外：A_gt > A（高强低韧弹性回弹大于颈缩塑性伸长）严禁误拦
    _make_scalar(
        {
            "tensile_strength_mpa": 1400.0,
            "agt_pct": 4.2,
            "elongation_after_fracture_pct": 3.5,
        },
        material_class="金属",
    )

    # 反例：Z = 1.0 / Z = 100% / Z < 0 拦截（含同义键任意排列防覆盖）
    for bad_z in (
        {"reduction_of_area_ratio": 1.0},
        {"reduction_of_area_pct": 100.0},
        {"reduction_of_area_ratio": -0.01},
        {"z_pct": -5.0},
        {"z_ratio": 1.0, "z_pct": 99.99999},
        {"z_pct": 99.99999, "z_ratio": 1.0},
    ):
        with pytest.raises(ValidationError, match="断面收缩率"):
            _make_scalar(bad_z, material_class="金属")

    # 反例：塑对塑 A_g > A 拦截（含跨单位但同塑口径）
    with pytest.raises(ValidationError, match="A_g <= A"):
        _make_scalar({"ag_pct": 15.0, "elongation_after_fracture_pct": 12.0}, material_class="金属")
    with pytest.raises(ValidationError, match="A_g <= A"):
        _make_scalar({"ag_ratio": 0.20, "a_pct": 15.0}, material_class="金属")

    # 反例：总对总 A_gt > A_t 拦截
    with pytest.raises(ValidationError, match="A_gt <= A_t"):
        _make_scalar({"agt_pct": 16.0, "at_pct": 14.0}, material_class="金属")

    # 反例：非负底线违背（A <= 0、A_g < 0、A_gt < 0、A_t < 0）
    for bad_metric in (
        {"elongation_after_fracture_pct": 0.0},
        {"a_ratio": -0.05},
        {"ag_pct": -0.1},
        {"agt_ratio": -0.01},
        {"at_pct": -1.0},
    ):
        with pytest.raises(ValidationError, match="规则 2"):
            _make_scalar(bad_metric, material_class="金属")

    # 无单位后缀的未知键保守跳过，不猜测单位
    rep = validate_scalar_metrics({"ag": 50, "a": 10, "z": 150, "custom_score": -999})
    assert rep.ok and not rep.warnings and rep.parsed_metrics == {}


# ---------------------------------------------------------------------------
# 规则 3：工程曲线静力韧度 U_T 数学边界
# ---------------------------------------------------------------------------


def test_rule3_static_toughness_computation_ringing_and_contract_bounds() -> None:
    # 含断后负向传感器振铃与微小回跳点的工程曲线：在确认断裂点截断并严格满足数学界
    strains = [0.0, 0.01, 0.02, 0.0195, 0.03, 0.035, 0.04]
    stresses = [0.0, 50.0, 100.0, 95.0, 80.0, -3.0, -8.0]
    res = compute_engineering_static_toughness(strains, stresses, fracture_confirmed=True)
    assert res.method == STATIC_TOUGHNESS_METHOD
    assert res.peak_stress_clamped_mpa == pytest.approx(100.0)
    assert res.fracture_index == 5
    assert res.strain_span == pytest.approx(0.035)
    assert res.recorded_interval_strain_span == pytest.approx(0.04)
    assert res.skipped_backstep_points == 1
    assert res.toughness_mj_m3 is not None
    # 0->0.01: 0.25; 0.01->0.02: 0.75; skip 0.0195 (backstep), then reload 0.0195->0.03 crosses
    # x=0.02 at interpolated sigma = 95 + (0.0005/0.0105)*(80-95) = 94.285714...
    expected_reload = 0.5 * ((95.0 + (0.0005 / 0.0105) * (80.0 - 95.0)) + 80.0) * 0.01
    assert res.toughness_mj_m3 == pytest.approx(0.25 + 0.75 + expected_reload + 0.20)
    assert 0.0 < res.toughness_mj_m3 <= res.upper_bound_mj_m3 * (1.0 + 1e-6)

    # 完整试样弹性加载-卸载曲线（ε=[0, 0.001, 0], σ=[0, 200, 0]）：即便标记 fracture_confirmed 也不写静力韧度
    elastic_unload = compute_engineering_static_toughness(
        [0.0, 0.001, 0.0], [0.0, 200.0, 0.0], fracture_confirmed=True
    )
    assert elastic_unload.fracture_drop_observed is False
    assert elastic_unload.toughness_mj_m3 is None
    assert elastic_unload.recorded_interval_energy_mj_m3 == pytest.approx(0.1)

    # 完整试样恒应变松弛（无独立断裂证据 fracture_confirmed=False）：
    # 即使应力跌破 5% 峰值，也绝不写成静力韧度，仅保留 1.5 MJ/m^3 区间能量
    relax = compute_engineering_static_toughness(
        [0.0, 0.01, 0.02, 0.02, 0.02, 0.02],
        [0.0, 100.0, 100.0, 50.0, 10.0, 4.0],
    )
    assert relax.toughness_mj_m3 is None
    assert relax.skip_reason == "fracture_unconfirmed"
    assert relax.recorded_interval_energy_mj_m3 == pytest.approx(1.5)

    # 断后残余正偏置尾段不得污染静力韧度（具备独立断裂证据 fracture_confirmed=True）：
    # [0, 0.01, 0.02, 0.02] / [0, 100, 100, 0] -> 1.5 MJ/m^3；追加 (1.0, 5) 后仅区间能量升至 3.95，韧度恒为 1.5
    frac_base = compute_engineering_static_toughness(
        [0.0, 0.01, 0.02, 0.02], [0.0, 100.0, 100.0, 0.0], fracture_confirmed=True
    )
    assert frac_base.fracture_index == 3
    assert frac_base.toughness_mj_m3 == pytest.approx(1.5)
    assert frac_base.recorded_interval_energy_mj_m3 == pytest.approx(1.5)

    frac_tail = compute_engineering_static_toughness(
        [0.0, 0.01, 0.02, 0.02, 1.0],
        [0.0, 100.0, 100.0, 0.0, 5.0],
        fracture_confirmed=True,
    )
    assert frac_tail.fracture_index == 3
    assert frac_tail.toughness_mj_m3 == pytest.approx(1.5)
    assert frac_tail.recorded_interval_energy_mj_m3 == pytest.approx(3.95)

    # 同应变断裂后零载尾段：ε=[0, 0.02, 0.02, 0.10], σ=[0, 100, 0, 0] 精确面积为 1.0（绝非 5.0）
    drop_res = compute_engineering_static_toughness(
        [0.0, 0.02, 0.02, 0.10], [0.0, 100.0, 0.0, 0.0], fracture_confirmed=True
    )
    assert drop_res.fracture_drop_observed is True
    assert drop_res.toughness_mj_m3 == pytest.approx(1.0)
    assert drop_res.recorded_interval_energy_mj_m3 == pytest.approx(1.0)

    # 卸载后以不同应力重返前沿但尚未断裂：ε=[0, 0.02, 0.01, 0.03], σ=[0, 100, 20, 80]
    # 前段 [0, 0.02] 面积 1.0；重载段在 x=0.02 处插值应力为 50，[0.02, 0.03] 面积 0.5*(50+80)*0.01=0.65
    unload_res = compute_engineering_static_toughness(
        [0.0, 0.02, 0.01, 0.03], [0.0, 100.0, 20.0, 80.0], fracture_confirmed=True
    )
    assert unload_res.fracture_drop_observed is False
    assert unload_res.toughness_mj_m3 is None
    assert unload_res.recorded_interval_energy_mj_m3 == pytest.approx(1.65)

    # 在同一卸载-重载曲线尾部追加断裂跌零 (0.035, 0.0) 后，确认断裂并写入静力韧度
    unload_frac = compute_engineering_static_toughness(
        [0.0, 0.02, 0.01, 0.03, 0.035],
        [0.0, 100.0, 20.0, 80.0, 0.0],
        fracture_confirmed=True,
    )
    assert unload_frac.fracture_drop_observed is True
    assert unload_frac.toughness_mj_m3 == pytest.approx(1.65 + 0.5 * 80.0 * 0.005)

    # 异常越界：U_T <= 0 或 U_T > R_m * delta_eps * (1 + 1e-6) 被明确捕获
    with pytest.raises(ValueError, match="规则 3"):
        validate_engineering_static_toughness(0.0, 100.0, 0.04)
    with pytest.raises(ValueError, match="规则 3"):
        validate_engineering_static_toughness(-0.5, 100.0, 0.04)
    with pytest.raises(ValueError, match="规则 3"):
        validate_engineering_static_toughness(4.01, 100.0, 0.04)

    # 全程反向卸载曲线（无前进加载面积）：返回能量不可用与明确跳过原因，不中止整批导入
    rev_res = compute_engineering_static_toughness([0.05, 0.04, 0.02], [10.0, 60.0, 100.0])
    assert rev_res.toughness_mj_m3 is None
    assert rev_res.recorded_interval_energy_mj_m3 is None
    assert rev_res.skip_reason == "no_forward_loading_area"

    # 长低载平台后重载（[0, 100, 0, ..., 0, 30]）：不判断裂，且扫描工作量严格随点数线性增长 O(N)
    class _CountingSeq:
        def __init__(self, data: list[float]) -> None:
            self._data = data
            self.reads = 0

        def __len__(self) -> int:
            return len(self._data)

        def __getitem__(self, item):
            if isinstance(item, slice):
                part = self._data[item]
                self.reads += len(part)
                return part
            self.reads += 1
            return self._data[item]

    def _probe_plateau_work(n_cycles: int) -> tuple[bool, int]:
        from tensile_kb.domain.mechanics import _detect_candidate_fracture_collapse_index

        # 多次进出低载区（10 -> 0 产生 n_cycles 个独立低载入口），末尾再明显重载至 30 MPa：
        # 单独锁住后缀扫描必须为 O(N)，若退化为逐候选扫描则会呈 O(N^2) 增长。
        sig = [0.0, 100.0]
        for _ in range(n_cycles):
            sig.extend([10.0, 0.0])
        sig.append(30.0)
        eps = [float(i) * 1e-4 for i in range(len(sig))]
        tracked_sig = _CountingSeq(sig)
        idx = _detect_candidate_fracture_collapse_index(eps, tracked_sig, 100.0)
        out = compute_engineering_static_toughness(eps, sig, fracture_confirmed=True)
        assert idx is None and out.fracture_drop_observed is False
        return out.fracture_drop_observed, tracked_sig.reads

    frac_small, reads_small = _probe_plateau_work(100)
    frac_large, reads_large = _probe_plateau_work(1000)
    assert frac_small is False and frac_large is False
    # 点数扩大 ~10 倍：O(N) 实现读取数扩大 ~10 倍，若退化为 O(N^2) 会扩大 ~100 倍
    assert reads_large < reads_small * 15

    # 旧版仅区间能量格式（使用 static_toughness_strain_span 回退）：同时核对旧上界，拒绝显式 null 或错上界
    CurveRecordContract(
        **_make_curve_base(
            peak_stress_mpa=100.0,
            feature_params={
                "recorded_interval_energy_mj_m3": 4.0,
                "static_toughness_strain_span": 0.05,
                "static_toughness_upper_bound_mj_m3": 5.0,
            },
        )
    )
    with pytest.raises(ValidationError, match="null"):
        CurveRecordContract(
            **_make_curve_base(
                peak_stress_mpa=100.0,
                feature_params={
                    "recorded_interval_energy_mj_m3": 4.0,
                    "static_toughness_strain_span": 0.05,
                    "static_toughness_upper_bound_mj_m3": None,
                },
            )
        )
    with pytest.raises(ValidationError, match="不一致"):
        CurveRecordContract(
            **_make_curve_base(
                peak_stress_mpa=100.0,
                feature_params={
                    "recorded_interval_energy_mj_m3": 4.0,
                    "static_toughness_strain_span": 0.05,
                    "static_toughness_upper_bound_mj_m3": 9.0,
                },
            )
        )

    # CurveRecordContract：engineering 口径拦截异常 U_T、峰值冲突与显式 null，允许历史缺字段
    CurveRecordContract(
        **_make_curve_base(
            feature_params={
                "static_toughness_mj_m3": 2.10,
                "static_toughness_strain_span": 0.04,
                "static_toughness_peak_stress_clamped_mpa": 100.0,
                "static_toughness_upper_bound_mj_m3": 4.0,
            }
        )
    )
    CurveRecordContract(**_make_curve_base(feature_params={}))

    with pytest.raises(ValidationError, match="规则 3"):
        CurveRecordContract(
            **_make_curve_base(
                feature_params={
                    "static_toughness_mj_m3": 5.5,
                    "static_toughness_strain_span": 0.04,
                    "static_toughness_peak_stress_clamped_mpa": 100.0,
                }
            )
        )
    # JSON 峰值不得覆盖曲线列 peak_stress_mpa=100 来放宽上界
    with pytest.raises(ValidationError, match="冲突"):
        CurveRecordContract(
            **_make_curve_base(
                peak_stress_mpa=100.0,
                feature_params={
                    "static_toughness_mj_m3": 9.0,
                    "static_toughness_strain_span": 0.05,
                    "static_toughness_peak_stress_clamped_mpa": 200.0,
                },
            )
        )
    # 省略冗余 JSON 峰值字段但列 peak_stress_mpa 存在时允许通过
    CurveRecordContract(
        **_make_curve_base(
            peak_stress_mpa=100.0,
            feature_params={
                "static_toughness_mj_m3": 4.0,
                "static_toughness_strain_span": 0.05,
            },
        )
    )
    # 显式 null（韧度或 JSON 峰值）与空列 peak_stress_mpa 均不可通过
    with pytest.raises(ValidationError, match="null"):
        CurveRecordContract(
            **_make_curve_base(feature_params={"static_toughness_mj_m3": None})
        )
    with pytest.raises(ValidationError, match="null"):
        CurveRecordContract(
            **_make_curve_base(
                peak_stress_mpa=100.0,
                feature_params={
                    "static_toughness_mj_m3": 4.0,
                    "static_toughness_strain_span": 0.05,
                    "static_toughness_peak_stress_clamped_mpa": None,
                },
            )
        )
    with pytest.raises(ValidationError, match="peak_stress_mpa"):
        CurveRecordContract(
            **_make_curve_base(
                peak_stress_mpa=None,
                feature_params={
                    "static_toughness_mj_m3": 9.0,
                    "static_toughness_strain_span": 0.05,
                    "static_toughness_peak_stress_clamped_mpa": 200.0,
                },
            )
        )

    # 非纯标距应变通道（crosshead / unknown / mixed）禁止在 CurveRecordContract 中声明材料静力韧度
    for non_gauge in (StrainMethod.CROSSHEAD_DISPLACEMENT, StrainMethod.UNKNOWN, StrainMethod.MIXED):
        with pytest.raises(ValidationError, match="非纯标距应变通道"):
            CurveRecordContract(
                **_make_curve_base(
                    strain_method=non_gauge,
                    peak_stress_mpa=100.0,
                    feature_params={
                        "static_toughness_mj_m3": 1.5,
                        "static_toughness_strain_span": 0.02,
                    },
                )
            )
        # 同来源仅声明区间/表观能量则合法放行
        CurveRecordContract(
            **_make_curve_base(
                strain_method=non_gauge,
                peak_stress_mpa=100.0,
                feature_params={
                    "recorded_interval_energy_mj_m3": 1.5,
                    "recorded_interval_strain_span": 0.02,
                },
            )
        )

    # 显式未确认断裂（fracture_confirmed=False / specimen_fracture_confirmed=False）禁止落盘材料静力韧度
    for flag_key in ("fracture_confirmed", "specimen_fracture_confirmed"):
        with pytest.raises(ValidationError, match="未确认断裂"):
            CurveRecordContract(
                **_make_curve_base(
                    peak_stress_mpa=100.0,
                    feature_params={
                        flag_key: False,
                        "static_toughness_mj_m3": 1.5,
                        "static_toughness_strain_span": 0.02,
                    },
                )
            )
        # 未确认断裂仅保留区间能量完全合法
        CurveRecordContract(
            **_make_curve_base(
                peak_stress_mpa=100.0,
                feature_params={
                    flag_key: False,
                    "recorded_interval_energy_mj_m3": 1.5,
                    "recorded_interval_strain_span": 0.02,
                },
            )
        )

    # 非工程口径 + 非纯标距通道也必须拒绝材料静力韧度（绝不因提前返回绕过）
    with pytest.raises(ValidationError, match="非纯标距应变通道"):
        CurveRecordContract(
            **_make_curve_base(
                stress_convention=StressConvention.TRUE,
                strain_method=StrainMethod.CROSSHEAD_DISPLACEMENT,
                feature_params={"static_toughness_mj_m3": 1.5},
            )
        )

    # 纯标距 true 与 load_only 口径绝不误套工程上界
    CurveRecordContract(
        **_make_curve_base(
            stress_convention=StressConvention.TRUE,
            feature_params={
                "static_toughness_mj_m3": 9.9,
                "static_toughness_strain_span": 0.04,
                "static_toughness_peak_stress_clamped_mpa": 100.0,
            },
        )
    )
    CurveRecordContract(
        **_make_curve_base(
            stress_convention=StressConvention.LOAD_ONLY,
            peak_stress_mpa=None,
            feature_params={"static_toughness_mj_m3": 9.9},
        )
    )


# ---------------------------------------------------------------------------
# 规则 4：预颈缩真应力-真应变换算守卫
# ---------------------------------------------------------------------------


def test_rule4_pre_necking_true_stress_strain_conversion_guard() -> None:
    strains = [0.0, 0.02, 0.05, 0.10]
    stresses = [0.0, 220.0, 340.0, 420.0]

    # 致密金属 + engineering + 纯标距（extensometer / dic_2d）+ epsilon <= epsilon_peak 精确换算
    for gauge_method in ("extensometer", "dic_2d"):
        res = convert_engineering_to_true_pre_necking(
            strains,
            stresses,
            stress_convention="engineering",
            material_class="金属",
            strain_method=gauge_method,
        )
        assert res.peak_index == 3
        assert res.peak_strain == pytest.approx(0.10)
        assert res.true_strain == pytest.approx([math.log(1.0 + e) for e in strains])
        assert res.true_stress_mpa == pytest.approx([s * (1.0 + e) for e, s in zip(strains, stresses)])

    # 省略 strain_method（缺省视为 unknown）与三种非标距应变来源均稳定拒绝
    with pytest.raises(ValueError, match="纯标距应变"):
        convert_engineering_to_true_pre_necking(
            [0.0, 0.01],
            [0.0, 200.0],
            stress_convention="engineering",
            material_class="金属",
        )
    for non_gauge in ("crosshead_displacement", "unknown", "mixed"):
        with pytest.raises(ValueError, match="纯标距应变"):
            convert_engineering_to_true_pre_necking(
                strains,
                stresses,
                stress_convention="engineering",
                material_class="金属",
                strain_method=non_gauge,
            )

    # 双通道（load_n + stress_mpa）峰位不一致：载荷在 0.10 达峰、应力在 0.15 达峰 -> 拒绝越过载荷峰
    with pytest.raises(ValueError, match="颈缩起始点"):
        convert_engineering_to_true_pre_necking(
            [0.0, 0.10, 0.15],
            [0.0, 100.0, 105.0],
            stress_convention="engineering",
            material_class="金属",
            strain_method="extensometer",
            loads_n=[0.0, 1000.0, 900.0],
        )
    # 峰位一致或截取至载荷峰前缀 [0, 0.10] 时通过
    dual_ok = convert_engineering_to_true_pre_necking(
        [0.0, 0.10],
        [0.0, 100.0],
        stress_convention="engineering",
        material_class="金属",
        strain_method="extensometer",
        loads_n=[0.0, 1000.0],
    )
    assert dual_ok.peak_strain == pytest.approx(0.10)

    # 越过最大力点（颈缩段）稳定拒绝
    post_neck_strains = [0.0, 0.02, 0.05, 0.10, 0.14]
    post_neck_stresses = [0.0, 220.0, 340.0, 420.0, 380.0]
    with pytest.raises(ValueError, match="颈缩起始点"):
        convert_engineering_to_true_pre_necking(
            post_neck_strains,
            post_neck_stresses,
            stress_convention="engineering",
            material_class="金属",
            strain_method="extensometer",
        )

    # 显式传入更大 peak_strain 绝不能放宽检测到的最大力点上限（0.16 > 检测峰值 0.12 必须拒绝）
    with pytest.raises(ValueError, match="颈缩起始点"):
        convert_engineering_to_true_pre_necking(
            [0.0, 0.16, 0.12],
            [0.0, 350.0, 400.0],
            stress_convention="engineering",
            material_class="金属",
            strain_method="extensometer",
            peak_strain=0.20,
        )

    # 显式传入更小 peak_strain 时收紧上限并拒绝越界点
    with pytest.raises(ValueError, match="颈缩起始点"):
        convert_engineering_to_true_pre_necking(
            strains,
            stresses,
            stress_convention="engineering",
            material_class="金属",
            strain_method="extensometer",
            peak_strain=0.05,
        )

    # 含 epsilon <= -1 非法输入拒绝
    for bad_eps in (-1.0, -1.2):
        with pytest.raises(ValueError, match="<="):
            convert_engineering_to_true_pre_necking(
                [0.0, bad_eps],
                [0.0, 100.0],
                stress_convention="engineering",
                material_class="金属",
                strain_method="extensometer",
            )

    # 非金属及非精确 '金属' 标签（高分子/复材/陶瓷/metal/带空白 ' 金属 '）稳定拒绝
    for non_metal in ("高分子", "复材", "陶瓷", "metal", " 金属 "):
        with pytest.raises(ValueError, match="致密金属"):
            convert_engineering_to_true_pre_necking(
                strains,
                stresses,
                stress_convention="engineering",
                material_class=non_metal,
                strain_method="extensometer",
            )

    # 非 engineering 口径（true / load_only / unknown）稳定拒绝
    for bad_conv in ("true", "load_only", "unknown"):
        with pytest.raises(ValueError, match="engineering"):
            convert_engineering_to_true_pre_necking(
                strains,
                stresses,
                stress_convention=bad_conv,
                material_class="金属",
                strain_method="extensometer",
            )


# ---------------------------------------------------------------------------
# 规则 5：sigma_y / E 弹性极限应变数量级校验（标量侧 + 曲线侧）
# ---------------------------------------------------------------------------


def test_rule5_yield_to_modulus_scalar_and_material_windows() -> None:
    # 退火纯铜/纯铝 (~4e-4)、块体非晶 (~0.018)、PEEK (~0.028) 均不被误报
    copper = validate_scalar_metrics(
        {"rp02_mpa": 46.0, "youngs_modulus_gpa": 115.0}, material_class="金属"
    )
    assert copper.ok and not copper.warnings

    bmg = validate_scalar_metrics(
        {"rp02_mpa": 1800.0, "youngs_modulus_gpa": 100.0}, material_class="金属"
    )
    assert bmg.ok and not bmg.warnings

    peek = validate_scalar_metrics(
        {"yield_strength_mpa": 98.0, "youngs_modulus_mpa": 3500.0}, material_class="高分子"
    )
    assert peek.ok and not peek.warnings

    # MPa/GPa 差 1000 倍单位错位被精准捕获（标量侧硬拦截）
    with pytest.raises(ValidationError, match="高危单位错位"):
        _make_scalar(
            {"rp02_mpa": 400.0, "youngs_modulus_mpa": 200.0},  # 误把 200 GPa 写成 200 MPa -> ratio=2.0
            material_class="金属",
        )
    with pytest.raises(ValidationError, match="高危单位错位"):
        _make_scalar(
            {"rp02_mpa": 0.4, "youngs_modulus_mpa": 200000.0},  # 误把 400 MPa 写成 0.4 -> ratio=2e-6
            material_class="金属",
        )

    # 显式声明横梁位移 / 表观模量的标量记录必须跳过规则 5（同数值真标距模量则仍被硬拦）
    _make_scalar(
        {"rp02_mpa": 400.0, "modulus_mpa": 200.0, "strain_method": "crosshead_displacement"},
        material_class="金属",
    )
    _make_scalar(
        {"rp02_mpa": 400.0, "modulus_mpa": 200.0, "slope_is_apparent_crosshead": True},
        material_class="金属",
    )
    with pytest.raises(ValidationError, match="高危单位错位"):
        _make_scalar(
            {"rp02_mpa": 400.0, "modulus_mpa": 200.0, "strain_method": "extensometer"},
            material_class="金属",
        )

    # 非极端越界（如金属 ratio=0.05 超出 [2e-4, 2.5e-2] 但 <= 0.5）：标量侧仅软告警不阻断入库
    _make_scalar({"rp02_mpa": 500.0, "youngs_modulus_gpa": 10.0}, material_class="金属")
    soft = validate_scalar_metrics(
        {"rp02_mpa": 500.0, "youngs_modulus_gpa": 10.0}, material_class="金属"
    )
    assert soft.ok
    assert [w.code for w in soft.warnings] == ["yield_to_modulus_out_of_window"]

    # 直接评估工具验证
    ev = evaluate_yield_to_modulus(400.0, 200.0, material_class="金属")
    assert ev.status == "extreme_unit_mismatch"


@pytest.mark.curves
def test_curve_ingest_toughness_true_eligibility_and_rule5_soft_flags(tmp_path: Path) -> None:
    pytest.importorskip("numpy")
    runner = CliRunner()

    def _run_curve(cfg_dict: dict, csv_text: str, name: str):
        sub = tmp_path / name
        inputs = sub / "inputs"
        inputs.mkdir(parents=True)
        cfg_path = sub / "cfg.yaml"
        db = sub / "kb.db"
        cfg_path.write_text(yaml.safe_dump(cfg_dict), encoding="utf-8")
        (inputs / "specimen.csv").write_text(csv_text, encoding="utf-8")
        res = runner.invoke(
            app,
            [
                "ingest",
                "curves",
                "--config",
                str(cfg_path),
                "--input-dir",
                str(inputs),
                "--channels-dir",
                str(sub / "channels"),
                "--db",
                str(db),
            ],
        )
        assert res.exit_code == 0, res.output
        with sqlite_session(db, readonly=True) as conn:
            curve = dict(conn.execute("SELECT * FROM curve_records").fetchone())
            exp = dict(conn.execute("SELECT * FROM experiment_records").fetchone())
            flags = [
                dict(r)
                for r in conn.execute(
                    "SELECT entry_kind, flag_code, human_verdict, rule_version FROM validity_reviews"
                ).fetchall()
            ]
        return db, curve, exp, flags

    # 1) 金属正常断裂曲线（退火纯铜：E=115000 MPa, sigma_y~46 MPa, ratio~4e-4，逐试样哈希确认断裂）-> 0 flag、写静力韧度且可换算真应力
    copper_csv = (
        "strain,stress\n"
        "0.00010,11.5\n"
        "0.00015,17.25\n"
        "0.00020,23.0\n"
        "0.00025,28.75\n"
        "0.00030,34.5\n"
        "0.00240,46.0\n"
        "0.05000,150.0\n"
        "0.15000,210.0\n"
        "0.20000,160.0\n"
        "0.22000,0.0\n"
    )
    metal_cfg = yaml.safe_load(METAL_CFG.read_bytes())
    metal_cfg["extraction"]["strain_range"] = [0.0001, 0.0003]
    metal_cfg["extraction"]["fracture_confirmations"] = [_confirm_spec("specimen.csv", copper_csv)]
    db_cu, curve_cu, exp_cu, flags_cu = _run_curve(metal_cfg, copper_csv, "copper")
    params_cu = json.loads(curve_cu["feature_params_json"])
    assert params_cu["true_stress_conversion_eligible"] is True
    assert params_cu["true_stress_conversion_reason"] == "eligible_pre_necking_prefix_up_to_peak_index"
    assert params_cu["true_stress_conversion_pre_necking_end_index"] == 7
    assert params_cu["true_stress_conversion_max_strain"] == pytest.approx(0.15)
    # 含峰后点的全曲线被换算器拒绝，按记录的前缀边界切片后可精确换算
    cu_eps = [0.00010, 0.00015, 0.00020, 0.00025, 0.00030, 0.00240, 0.05000, 0.15000, 0.20000, 0.22000]
    cu_sig = [11.5, 17.25, 23.0, 28.75, 34.5, 46.0, 150.0, 210.0, 160.0, 0.0]
    with pytest.raises(ValueError, match="颈缩起始点"):
        convert_engineering_to_true_pre_necking(
            cu_eps,
            cu_sig,
            stress_convention="engineering",
            material_class="金属",
            strain_method="extensometer",
        )
    end_idx = params_cu["true_stress_conversion_pre_necking_end_index"]
    cu_prefix = convert_engineering_to_true_pre_necking(
        cu_eps[: end_idx + 1],
        cu_sig[: end_idx + 1],
        stress_convention="engineering",
        material_class="金属",
        strain_method="extensometer",
    )
    assert cu_prefix.peak_strain == pytest.approx(0.15)
    assert params_cu["static_toughness_fracture_drop_observed"] is True
    assert params_cu["static_toughness_mj_m3"] > 0
    assert params_cu["yield_to_modulus_status"] == "ok"
    assert params_cu["yield_to_modulus_stress_source"] == "offset_yield_02_mpa"
    assert params_cu["yield_to_modulus_ratio"] == pytest.approx(46.0 / 115000.0, rel=0.05)
    assert flags_cu == []
    assert exp_cu["auto_review_status"] == "pass_preliminary"
    assert run_audit(db_cu, results_dir=tmp_path / "empty_res").passed

    # 1b) 峰前含回退应变超过峰值应变的金属曲线：[0, 0.08, 0.05] / [0, 100, 110]
    # 提取器适用性标记必须与换算守卫保持一致（均为 False / 拒绝）
    backstep_metal_cfg = yaml.safe_load(METAL_CFG.read_bytes())
    backstep_metal_cfg["extraction"]["strain_range"] = None
    _, curve_bm, _, _ = _run_curve(
        backstep_metal_cfg, "strain,stress\n0.0,0.0\n0.08,100.0\n0.05,110.0\n", "metal_backstep_peak"
    )
    params_bm = json.loads(curve_bm["feature_params_json"])
    assert params_bm["true_stress_conversion_eligible"] is False
    assert params_bm["true_stress_conversion_reason"] == "pre_necking_strain_exceeds_peak_strain"
    with pytest.raises(ValueError, match="颈缩起始点"):
        convert_engineering_to_true_pre_necking(
            [0.0, 0.08, 0.05],
            [0.0, 100.0, 110.0],
            stress_convention="engineering",
            material_class="金属",
            strain_method="extensometer",
        )

    # 1c) 纯预颈缩截断金属曲线（仍在上升未拉断）：
    # - 标记 eligible_full_curve_pre_necking（dic_2d / extensometer 通过；crosshead/unknown/mixed 拒绝）
    # - 绝不写 static_toughness_mj_m3，仅记 recorded_interval_energy_mj_m3
    def _confirmed_metal_cfg(csv_text: str, *, rel: str = "specimen.csv") -> dict:
        c = yaml.safe_load(METAL_CFG.read_bytes())
        c["extraction"]["strain_range"] = None
        c["extraction"]["fracture_confirmations"] = [_confirm_spec(rel, csv_text)]
        return c

    pre_csv = "strain,stress\n0.0,0.0\n0.02,220.0\n0.05,340.0\n0.10,420.0\n"
    _, curve_pre, _, _ = _run_curve(_confirmed_metal_cfg(pre_csv), pre_csv, "metal_pre_only")
    params_pre = json.loads(curve_pre["feature_params_json"])
    assert params_pre["true_stress_conversion_eligible"] is True
    assert params_pre["true_stress_conversion_reason"] == "eligible_full_curve_pre_necking"
    assert params_pre["true_stress_conversion_pre_necking_end_index"] == 3
    assert "static_toughness_mj_m3" not in params_pre
    assert params_pre["static_toughness_fracture_drop_observed"] is False
    assert params_pre["static_toughness_skip_reason"] == "no_confirmed_fracture_boundary"
    assert params_pre["recorded_interval_energy_mj_m3"] == pytest.approx(29.6)

    # 1c-ii) 入库回归：
    # - 完整试样弹性加载-卸载 [0, 0.001, 0] / [0, 200, 0] 只写区间能量 0.1，不写静力韧度；
    # - 恒应变松弛 [0, 0.01, 0.02, 0.02, 0.02, 0.02] / [0, 100, 100, 50, 10, 4] 无独立断裂证据时不写静力韧度；
    # - 截头曲线 (0.01, 100), (0.02, 100), (0.02, 0) 即使确认断裂也只写区间能量 1.0，不补造起点；
    # - 确认断裂曲线追加残余正偏置尾段 (1.0, 5) 只改变区间能量（1.5 -> 3.95），不改变静力韧度（恒为 1.5）；
    # - 同一断裂曲线跨五种 strain_method：仅 extensometer / dic_2d 写材料静力韧度，非纯标距只写区间/表观能量。
    el_un_csv = "strain,stress\n0.0,0.0\n0.001,200.0\n0.0,0.0\n"
    _, curve_el_un, _, _ = _run_curve(_confirmed_metal_cfg(el_un_csv), el_un_csv, "elastic_unload_intact")
    p_eu = json.loads(curve_el_un["feature_params_json"])
    assert "static_toughness_mj_m3" not in p_eu
    assert p_eu["recorded_interval_energy_mj_m3"] == pytest.approx(0.1)

    relax_csv = "strain,stress\n0.0,0.0\n0.01,100.0\n0.02,100.0\n0.02,50.0\n0.02,10.0\n0.02,4.0\n"
    _, curve_relax, _, _ = _run_curve(backstep_metal_cfg, relax_csv, "const_strain_relaxation")
    p_rx = json.loads(curve_relax["feature_params_json"])
    assert "static_toughness_mj_m3" not in p_rx
    assert p_rx["static_toughness_skip_reason"] == "fracture_unconfirmed"
    assert p_rx["recorded_interval_energy_mj_m3"] == pytest.approx(1.5)

    head_trunc_csv = "strain,stress\n0.01,100.0\n0.02,100.0\n0.02,0.0\n"
    _, curve_ht, _, _ = _run_curve(_confirmed_metal_cfg(head_trunc_csv), head_trunc_csv, "head_truncated")
    p_ht = json.loads(curve_ht["feature_params_json"])
    assert "static_toughness_mj_m3" not in p_ht
    assert p_ht["static_toughness_skip_reason"] == "missing_initial_loading_origin"
    assert p_ht["recorded_interval_energy_mj_m3"] == pytest.approx(1.0)

    ft_csv = "strain,stress\n0.0,0.0\n0.01,100.0\n0.02,100.0\n0.02,0.0\n1.0,5.0\n"
    _, curve_ft, _, _ = _run_curve(_confirmed_metal_cfg(ft_csv), ft_csv, "fractured_with_bias_tail")
    p_ft = json.loads(curve_ft["feature_params_json"])
    assert p_ft["static_toughness_mj_m3"] == pytest.approx(1.5)
    assert p_ft["recorded_interval_energy_mj_m3"] == pytest.approx(3.95)

    frac_5_csv = "strain,stress\n0.0,0.0\n0.01,100.0\n0.02,100.0\n0.02,0.0\n"
    for sm, expect_ut in (
        ("extensometer", True),
        ("dic_2d", True),
        ("crosshead_displacement", False),
        ("unknown", False),
        ("mixed", False),
    ):
        sm_ut_cfg = _confirmed_metal_cfg(frac_5_csv)
        sm_ut_cfg["strain_method"] = sm
        _, c_sm_ut, _, _ = _run_curve(sm_ut_cfg, frac_5_csv, f"toughness_sm_{sm}")
        p_sm_ut = json.loads(c_sm_ut["feature_params_json"])
        assert p_sm_ut["recorded_interval_energy_mj_m3"] == pytest.approx(1.5)
        if expect_ut:
            assert p_sm_ut["static_toughness_mj_m3"] == pytest.approx(1.5)
            assert p_sm_ut["energy_integral_is_apparent_non_gauge"] is False
        else:
            assert "static_toughness_mj_m3" not in p_sm_ut
            assert p_sm_ut["energy_integral_is_apparent_non_gauge"] is True
            assert p_sm_ut["static_toughness_skip_reason"] == "strain_method_not_pure_gauge"

    # 1c-ii-b) 同批双文件 + 同路径换样 + XLSX 工作表隔离回归：
    # 1) 同批双文件仅确认 fractured.csv -> 仅 fractured.csv 写韧度；
    # 2) 用未断裂松弛曲线覆盖 fractured.csv 后重跑原配置 -> SHA-256 失配，不再继承旧断裂确认；
    # 3) 同一 XLSX 工作簿仅确认 Sheet1，导入 Sheet2 时不得继承 Sheet1 的断裂确认。
    pair_sub = tmp_path / "per_specimen_fracture_batch"
    pair_in = pair_sub / "inputs"
    pair_in.mkdir(parents=True)
    pair_cfg_dict = yaml.safe_load(METAL_CFG.read_bytes())
    pair_cfg_dict["extraction"]["strain_range"] = None
    pair_cfg_dict["extraction"]["fracture_confirmations"] = [_confirm_spec("fractured.csv", frac_5_csv)]
    pair_cfg = pair_sub / "cfg.yaml"
    pair_db = pair_sub / "kb.db"
    pair_cfg.write_text(yaml.safe_dump(pair_cfg_dict), encoding="utf-8")
    (pair_in / "fractured.csv").write_text(frac_5_csv, encoding="utf-8")
    (pair_in / "relaxation.csv").write_text(relax_csv, encoding="utf-8")
    pair_args = [
        "ingest",
        "curves",
        "--config",
        str(pair_cfg),
        "--input-dir",
        str(pair_in),
        "--channels-dir",
        str(pair_sub / "channels"),
        "--db",
        str(pair_db),
    ]
    pair_res = runner.invoke(app, pair_args)
    assert pair_res.exit_code == 0, pair_res.output
    with sqlite_session(pair_db, readonly=True) as conn:
        pair_map = {
            r["source_file_rel"]: json.loads(r["feature_params_json"])
            for r in conn.execute("SELECT source_file_rel, feature_params_json FROM curve_records")
        }
    assert pair_map["fractured.csv"]["specimen_fracture_confirmed"] is True
    assert pair_map["fractured.csv"]["static_toughness_mj_m3"] == pytest.approx(1.5)
    assert pair_map["relaxation.csv"]["specimen_fracture_confirmed"] is False
    assert "static_toughness_mj_m3" not in pair_map["relaxation.csv"]
    assert pair_map["relaxation.csv"]["recorded_interval_energy_mj_m3"] == pytest.approx(1.5)

    # 同路径换样：用松弛曲线覆盖 fractured.csv 后重导，必须未确认断裂、仅保留区间能量
    (pair_in / "fractured.csv").write_text(relax_csv, encoding="utf-8")
    pair_res2 = runner.invoke(app, pair_args)
    assert pair_res2.exit_code == 0, pair_res2.output
    with sqlite_session(pair_db, readonly=True) as conn:
        replaced = json.loads(
            conn.execute(
                "SELECT feature_params_json FROM curve_records WHERE source_file_rel='fractured.csv'"
            ).fetchone()[0]
        )
    assert replaced["specimen_fracture_confirmed"] is False
    assert "static_toughness_mj_m3" not in replaced
    assert replaced["recorded_interval_energy_mj_m3"] == pytest.approx(1.5)

    # 工作簿按工作表区分断裂确认：仅确认 Sheet1 时，导入同文件 Sheet2 不得继承确认
    xl = pytest.importorskip("openpyxl")
    wb_sub = tmp_path / "xlsx_sheet_confirm"
    wb_in = wb_sub / "inputs"
    wb_in.mkdir(parents=True)
    wb = xl.Workbook()
    ws1 = wb.active
    ws1.title = "Sheet1"
    ws1.append(["strain", "stress"])
    for eps, sig in [(0.0, 0.0), (0.01, 100.0), (0.02, 100.0), (0.02, 0.0)]:
        ws1.append([eps, sig])
    ws2 = wb.create_sheet("Sheet2")
    ws2.append(["strain", "stress"])
    for eps, sig in [(0.0, 0.0), (0.01, 100.0), (0.02, 100.0), (0.02, 50.0), (0.02, 10.0), (0.02, 4.0)]:
        ws2.append([eps, sig])
    wb_file = wb_in / "multi.xlsx"
    wb.save(wb_file)
    wb_bytes = wb_file.read_bytes()
    wb_cfg_dict = yaml.safe_load(METAL_CFG.read_bytes())
    wb_cfg_dict.update(file_format="xlsx", file_glob="*.xlsx", sheet_name="Sheet2")
    wb_cfg_dict["extraction"]["strain_range"] = None
    wb_cfg_dict["extraction"]["fracture_confirmations"] = [
        _confirm_spec("multi.xlsx", wb_bytes, sheet="Sheet1")
    ]
    wb_cfg = wb_sub / "cfg.yaml"
    wb_db = wb_sub / "kb.db"
    wb_cfg.write_text(yaml.safe_dump(wb_cfg_dict), encoding="utf-8")
    wb_res = runner.invoke(
        app,
        [
            "ingest",
            "curves",
            "--config",
            str(wb_cfg),
            "--input-dir",
            str(wb_in),
            "--channels-dir",
            str(wb_sub / "channels"),
            "--db",
            str(wb_db),
        ],
    )
    assert wb_res.exit_code == 0, wb_res.output
    with sqlite_session(wb_db, readonly=True) as conn:
        s2_params = json.loads(
            conn.execute("SELECT feature_params_json FROM curve_records").fetchone()[0]
        )
    assert s2_params["specimen_fracture_confirmed"] is False
    assert "static_toughness_mj_m3" not in s2_params
    assert s2_params["recorded_interval_energy_mj_m3"] == pytest.approx(1.5)

    # 1c-iii) 峰后回退卸载至零后追加重复零载平台（ε=[0, 0.10, 0.20, 0.1985, 0.1985], σ=[0, 400, 300, 0, 0]）：
    # 必须保留 55 MJ/m^3 区间能量且绝不写成静力韧度
    up_csv = "strain,stress\n0.0,0.0\n0.10,400.0\n0.20,300.0\n0.1985,0.0\n0.1985,0.0\n"
    _, curve_un_plat, _, _ = _run_curve(_confirmed_metal_cfg(up_csv), up_csv, "unload_then_zero_plateau")
    p_up = json.loads(curve_un_plat["feature_params_json"])
    assert "static_toughness_mj_m3" not in p_up
    assert p_up["recorded_interval_energy_mj_m3"] == pytest.approx(55.0)

    # 1c-iv) 退化断裂前缀（从峰值起垂直跌零 ε=[0.02, 0.02, 0.04], σ=[100, 0, 5]）：
    # 批次成功、保留 0.05 MJ/m^3 区间能量、省略 static_toughness_mj_m3
    dp_csv = "strain,stress\n0.02,100.0\n0.02,0.0\n0.04,5.0\n"
    _, curve_deg_pre, _, _ = _run_curve(
        _confirmed_metal_cfg(dp_csv), dp_csv, "degenerate_pre_fracture_prefix"
    )
    p_dp = json.loads(curve_deg_pre["feature_params_json"])
    assert "static_toughness_mj_m3" not in p_dp
    assert p_dp["recorded_interval_energy_mj_m3"] == pytest.approx(0.05)
    assert p_dp["static_toughness_skip_reason"] == "degenerate_pre_fracture_loading_segment"

    # 1c-v) 混合批次：全程反向卸载曲线 [0.02, 0.01, 0]/[100, 50, 0] 与正常曲线同批导入，
    # 整批成功入库，正常曲线正常落盘，卸载曲线不写能量字段且标明 no_forward_loading_area
    mix_sub = tmp_path / "mixed_batch_unload"
    mix_in = mix_sub / "inputs"
    mix_in.mkdir(parents=True)
    mix_cfg = mix_sub / "cfg.yaml"
    mix_db = mix_sub / "kb.db"
    mix_cfg_dict = yaml.safe_load(METAL_CFG.read_bytes())
    mix_cfg_dict["extraction"]["strain_range"] = None
    mix_cfg_dict["extraction"]["fracture_confirmations"] = [_confirm_spec("normal.csv", frac_5_csv)]
    mix_cfg.write_text(yaml.safe_dump(mix_cfg_dict), encoding="utf-8")
    (mix_in / "normal.csv").write_text(
        "strain,stress\n0.0,0.0\n0.01,100.0\n0.02,100.0\n0.02,0.0\n", encoding="utf-8"
    )
    (mix_in / "reverse_only.csv").write_text(
        "strain,stress\n0.02,100.0\n0.01,50.0\n0.0,0.0\n", encoding="utf-8"
    )
    mix_res = runner.invoke(
        app,
        [
            "ingest",
            "curves",
            "--config",
            str(mix_cfg),
            "--input-dir",
            str(mix_in),
            "--channels-dir",
            str(mix_sub / "channels"),
            "--db",
            str(mix_db),
        ],
    )
    assert mix_res.exit_code == 0, mix_res.output
    with sqlite_session(mix_db, readonly=True) as conn:
        by_file = {
            r["source_file_rel"]: json.loads(r["feature_params_json"])
            for r in conn.execute("SELECT source_file_rel, feature_params_json FROM curve_records")
        }
    assert set(by_file) == {"normal.csv", "reverse_only.csv"}
    assert by_file["normal.csv"]["static_toughness_mj_m3"] == pytest.approx(1.5)
    assert "static_toughness_mj_m3" not in by_file["reverse_only.csv"]
    assert "recorded_interval_energy_mj_m3" not in by_file["reverse_only.csv"]
    assert by_file["reverse_only.csv"]["static_toughness_skip_reason"] == "no_forward_loading_area"

    for sm, expected_ok in (
        ("dic_2d", True),
        ("extensometer", True),
        ("crosshead_displacement", False),
        ("unknown", False),
        ("mixed", False),
    ):
        sm_cfg = yaml.safe_load(METAL_CFG.read_bytes())
        sm_cfg["strain_method"] = sm
        sm_cfg["extraction"]["strain_range"] = None
        _, c_sm, _, _ = _run_curve(sm_cfg, pre_csv, f"metal_sm_{sm}")
        p_sm = json.loads(c_sm["feature_params_json"])
        assert p_sm["true_stress_conversion_eligible"] is expected_ok

    # 1d) 双通道（load_n + stress_mpa）：峰位不一致时以最大力点收紧前缀边界；峰位一致时全段适用
    dual_cfg = yaml.safe_load(METAL_CFG.read_bytes())
    dual_cfg["extraction"]["strain_range"] = None
    dual_cfg["columns"] = {
        "strain": {"source_column": "strain", "unit": "ratio"},
        "load_n": {"source_column": "load", "unit": "N"},
        "stress_mpa": {"source_column": "stress", "unit": "MPa"},
    }
    _, c_dual_mis, _, _ = _run_curve(
        dual_cfg,
        "strain,load,stress\n0.0,0,0\n0.10,1000,100\n0.15,900,105\n",
        "metal_dual_mismatch",
    )
    p_dm = json.loads(c_dual_mis["feature_params_json"])
    assert p_dm["true_stress_conversion_eligible"] is True
    assert p_dm["true_stress_conversion_reason"] == "eligible_pre_necking_prefix_up_to_peak_index"
    assert p_dm["true_stress_conversion_pre_necking_end_index"] == 1
    assert p_dm["true_stress_conversion_max_strain"] == pytest.approx(0.10)

    _, c_dual_ok, _, _ = _run_curve(
        dual_cfg,
        "strain,load,stress\n0.0,0,0\n0.10,1000,100\n",
        "metal_dual_aligned",
    )
    p_da = json.loads(c_dual_ok["feature_params_json"])
    assert p_da["true_stress_conversion_eligible"] is True
    assert p_da["true_stress_conversion_reason"] == "eligible_full_curve_pre_necking"
    assert p_da["true_stress_conversion_pre_necking_end_index"] == 1

    # 2) 曲线侧存在真实 0.2% 偏置屈服点的高危单位错位（百分数应变误当小数导入，ratio > 0.5）
    # -> 写入 auto_flag (绝不阻断入库、绝不写 human_verdict) 且 auto_review_status='review_required'
    bad_unit_cfg = yaml.safe_load(PEEK_CFG.read_bytes())
    bad_unit_cfg["extraction"]["strain_range"] = [0.05, 0.25]  # 原始应变实为 % 却按 ratio 读入
    bad_unit_csv = (
        "strain,stress\n"
        "0.05,1.75\n"
        "0.10,3.50\n"
        "0.15,5.25\n"
        "0.20,7.00\n"
        "0.25,8.75\n"
        "2.00,70.0\n"
        "3.00,98.0\n"
        "4.00,90.0\n"
    )
    _, curve_bad, exp_bad, flags_bad = _run_curve(bad_unit_cfg, bad_unit_csv, "bad_unit")
    params_bad = json.loads(curve_bad["feature_params_json"])
    assert params_bad["true_stress_conversion_eligible"] is False
    assert params_bad["yield_to_modulus_stress_source"] == "offset_yield_02_mpa"
    assert params_bad["yield_to_modulus_status"] == "extreme_unit_mismatch"
    assert exp_bad["auto_review_status"] == "review_required"
    assert [f["flag_code"] for f in flags_bad] == [CurveAutoFlagCode.YIELD_TO_MODULUS_UNIT_MISMATCH]
    assert all(f["entry_kind"] == "auto_flag" and f["human_verdict"] is None for f in flags_bad)

    # 2b) 线性弹性脆断高分子（无 0.2% 偏置交点，E=10 MPa 拉伸至 ε=0.6, σ=6 MPa）：
    # 绝不用峰值应力冒充屈服应力，必须跳过规则 5（零规则 5 标旗）
    brittle_poly_cfg = yaml.safe_load(PEEK_CFG.read_bytes())
    brittle_poly_cfg["extraction"]["strain_range"] = [0.05, 0.25]
    brittle_poly_csv = (
        "strain,stress\n"
        "0.05,0.5\n0.10,1.0\n0.15,1.5\n0.20,2.0\n0.25,2.5\n0.60,6.0\n"
    )
    _, curve_bp, exp_bp, flags_bp = _run_curve(brittle_poly_cfg, brittle_poly_csv, "brittle_poly")
    params_bp = json.loads(curve_bp["feature_params_json"])
    assert params_bp["yield_to_modulus_skip_reason"] == "no_offset_yield_detected"
    assert "yield_to_modulus_ratio" not in params_bp
    assert flags_bp == [] and exp_bp["auto_review_status"] == "pass_preliminary"

    # 2b-ii) 恒应变垂直应力跌落 (0.60, 6.0) -> (0.60, 5.9) -> (0.70, 7.0) 严禁误判为 0.2% 偏置屈服
    const_strain_drop_csv = (
        "strain,stress\n"
        "0.05,0.5\n0.10,1.0\n0.15,1.5\n0.20,2.0\n0.25,2.5\n0.60,6.0\n0.60,5.9\n0.70,7.0\n"
    )
    _, curve_csd, exp_csd, flags_csd = _run_curve(
        brittle_poly_cfg, const_strain_drop_csv, "const_strain_drop"
    )
    params_csd = json.loads(curve_csd["feature_params_json"])
    assert params_csd["yield_to_modulus_skip_reason"] == "no_offset_yield_detected"
    assert "offset_yield_02_mpa" not in params_csd
    assert flags_csd == [] and exp_csd["auto_review_status"] == "pass_preliminary"

    # 2c) strain_method='mixed'（线性段来源不明）必须跳过规则 5；含 ε <= -1 的金属曲线标为不可真应变换算
    mixed_cfg = yaml.safe_load(PEEK_CFG.read_bytes())
    mixed_cfg["strain_method"] = "mixed"
    mixed_cfg["extraction"]["strain_range"] = [0.05, 0.25]
    _, curve_mx, exp_mx, flags_mx = _run_curve(mixed_cfg, bad_unit_csv, "mixed_skip")
    assert json.loads(curve_mx["feature_params_json"])["yield_to_modulus_skip_reason"] == "strain_method_not_pure_gauge"
    assert flags_mx == [] and exp_mx["auto_review_status"] == "pass_preliminary"

    neg_eps_metal_csv = (
        "strain,stress\n"
        "-1.0,0.0\n0.00010,11.5\n0.00015,17.25\n0.00020,23.0\n0.00025,28.75\n0.00030,34.5\n0.05,150.0\n"
    )
    _, curve_neg, _, _ = _run_curve(metal_cfg, neg_eps_metal_csv, "metal_neg_eps")
    params_neg = json.loads(curve_neg["feature_params_json"])
    assert params_neg["true_stress_conversion_eligible"] is False
    assert params_neg["true_stress_conversion_reason"] == "invalid_strain_at_or_below_minus_one"

    # 2d) 低 R^2 与非正斜率均跳过规则 5，绝不误标单位错位（保留各自独立拟合告警）
    low_r2_csv = (
        "strain,stress\n"
        "0.0005,10\n0.0010,2\n0.0015,15\n0.0020,3\n0.0025,20\n0.0300,90\n"
    )
    _, curve_lr2, _, flags_lr2 = _run_curve(yaml.safe_load(PEEK_CFG.read_bytes()), low_r2_csv, "low_r2")
    assert json.loads(curve_lr2["feature_params_json"])["yield_to_modulus_skip_reason"] == "low_linear_r2"
    assert CurveAutoFlagCode.YIELD_TO_MODULUS_UNIT_MISMATCH not in [f["flag_code"] for f in flags_lr2]
    assert CurveAutoFlagCode.YIELD_TO_MODULUS_ANOMALY not in [f["flag_code"] for f in flags_lr2]

    neg_slope_csv = (
        "strain,stress\n"
        "0.0005,10.0\n0.0010,8.0\n0.0015,6.0\n0.0020,4.0\n0.0025,2.0\n0.0300,90.0\n"
    )
    _, curve_ns, _, flags_ns = _run_curve(yaml.safe_load(PEEK_CFG.read_bytes()), neg_slope_csv, "neg_slope")
    assert json.loads(curve_ns["feature_params_json"])["yield_to_modulus_skip_reason"] == "non_positive_linear_slope"
    assert CurveAutoFlagCode.YIELD_TO_MODULUS_UNIT_MISMATCH not in [f["flag_code"] for f in flags_ns]

    # 3) 横梁位移表观斜率（slope_is_apparent_crosshead=True）严禁触发 sigma_y / E 误报
    crosshead_cfg = yaml.safe_load(PEEK_CFG.read_bytes())
    crosshead_cfg["strain_method"] = "crosshead_displacement"
    crosshead_cfg["extraction"]["strain_range"] = [0.05, 0.25]
    _, curve_ch, exp_ch, flags_ch = _run_curve(crosshead_cfg, bad_unit_csv, "crosshead_skip")
    params_ch = json.loads(curve_ch["feature_params_json"])
    assert curve_ch["slope_is_apparent_crosshead"] == 1
    assert params_ch["yield_to_modulus_skip_reason"] == "apparent_crosshead_slope"
    assert "yield_to_modulus_ratio" not in params_ch
    assert flags_ch == []
    assert exp_ch["auto_review_status"] == "pass_preliminary"

    # 4) 金属 true 口径曲线不计算工程韧度上界，且标记不可再做工程->真应力换算
    true_cfg = yaml.safe_load(METAL_CFG.read_bytes())
    true_cfg["stress_convention"] = "true"
    true_cfg["extraction"]["strain_range"] = [0.0001, 0.0003]
    _, curve_true, _, _ = _run_curve(true_cfg, copper_csv, "metal_true")
    params_true = json.loads(curve_true["feature_params_json"])
    assert "static_toughness_mj_m3" not in params_true
    assert params_true["true_stress_conversion_eligible"] is False

    # 5) 块体非晶（ratio~0.018）与 PEEK（ratio~0.028）曲线侧均不被误报；
    #    金属非极端越窗（ratio=0.06 超出 [2e-4, 2.5e-2] 但 <= 0.5）触发软标旗 YIELD_TO_MODULUS_ANOMALY
    bmg_cfg = yaml.safe_load(METAL_CFG.read_bytes())
    bmg_cfg["extraction"]["strain_range"] = [0.0005, 0.0020]
    bmg_csv = (
        "strain,stress\n"
        "0.0005,50.0\n0.0008,80.0\n0.0012,120.0\n0.0016,160.0\n0.0020,200.0\n"
        "0.0180,1790.0\n0.0200,1800.0\n0.0220,1820.0\n"
    )
    _, curve_bmg, exp_bmg, flags_bmg = _run_curve(bmg_cfg, bmg_csv, "bmg")
    assert json.loads(curve_bmg["feature_params_json"])["yield_to_modulus_status"] == "ok"
    assert flags_bmg == [] and exp_bmg["auto_review_status"] == "pass_preliminary"

    peek_cfg = yaml.safe_load(PEEK_CFG.read_bytes())
    peek_csv = (
        "strain,stress\n"
        "0.0005,1.75\n0.0010,3.50\n0.0015,5.25\n0.0020,7.00\n0.0025,8.75\n"
        "0.0250,87.5\n0.0300,98.0\n0.0350,100.0\n0.0600,72.0\n"
    )
    _, curve_pk, exp_pk, flags_pk = _run_curve(peek_cfg, peek_csv, "peek_ok")
    params_pk = json.loads(curve_pk["feature_params_json"])
    assert params_pk["yield_to_modulus_status"] == "ok"
    assert params_pk["true_stress_conversion_eligible"] is False
    assert flags_pk == [] and exp_pk["auto_review_status"] == "pass_preliminary"

    anom_csv = (
        "strain,stress\n"
        "0.0005,5.0\n0.0008,8.0\n0.0012,12.0\n0.0016,16.0\n0.0020,20.0\n"
        "0.0550,550.0\n0.0650,600.0\n"  # E=10000 MPa, Rp0.2~575 MPa -> ratio~0.058 (out of metal [2e-4, 2.5e-2])
    )
    _, curve_an, exp_an, flags_an = _run_curve(bmg_cfg, anom_csv, "metal_anom")
    assert json.loads(curve_an["feature_params_json"])["yield_to_modulus_status"] == "out_of_material_window"
    assert [f["flag_code"] for f in flags_an] == [CurveAutoFlagCode.YIELD_TO_MODULUS_ANOMALY]
    assert exp_an["auto_review_status"] == "review_required"
    assert all(f["entry_kind"] == "auto_flag" and f["human_verdict"] is None for f in flags_an)


# ---------------------------------------------------------------------------
# tkb audit 只读账本核验（规则 1/2/3/5 拦截与软告警）
# ---------------------------------------------------------------------------


def test_audit_catches_scalar_and_curve_toughness_violations_and_surfaces_soft_warnings(
    tmp_path: Path,
) -> None:
    db = tmp_path / "audit_phys.db"
    init_database(db)
    empty_res = tmp_path / "results"
    empty_res.mkdir()

    with sqlite_session(db) as conn:
        conn.executescript(
            """
            INSERT INTO datasets(dataset_id, name, data_modality, origin) VALUES
                ('ds_s', 'Scalars', 'scalar_table', 'public_dataset'),
                ('ds_c', 'Curves', 'public_curve_only', 'public_dataset');
            INSERT INTO ingest_batches(batch_id, dataset_id, importer_version, status) VALUES
                ('b_s', 'ds_s', 'v1', 'succeeded'),
                ('b_c', 'ds_c', 'v1', 'succeeded');
            INSERT INTO experiment_records(record_id, dataset_id, batch_id, source_record_id,
                data_modality, origin, material_class, strain_method) VALUES
                ('rec_eng_legacy', 'ds_c', 'b_c', 'legacy.csv', 'public_curve_only', 'public_dataset', '高分子', 'unknown'),
                ('rec_eng_bad', 'ds_c', 'b_c', 'bad.csv', 'public_curve_only', 'public_dataset', '金属', 'extensometer'),
                ('rec_true_ok', 'ds_c', 'b_c', 'true.csv', 'public_curve_only', 'public_dataset', '金属', 'extensometer');
            """
        )
        # 合法 + 仅触发软告警的标量记录（金属 ratio=0.04 超出 [2e-4, 2.5e-2] 但 <= 0.5）
        conn.execute(
            """
            INSERT INTO scalar_benchmarks(
                benchmark_id, dataset_id, batch_id, source_row_id, material_class,
                process_params_json, reported_metrics_json, raw_row_json
            ) VALUES (
                'sb_soft', 'ds_s', 'b_s', '1', '金属',
                '{"t":23}', '{"rp02_mpa":400,"rm_mpa":500,"youngs_modulus_gpa":10}', '{"id":1}'
            )
            """
        )
        # 历史未含韧度的工程曲线 + 含超界韧度的 true 曲线 -> 均不误报
        conn.execute(
            """
            INSERT INTO curve_records(
                curve_id, record_id, data_modality, source_file_rel, file_sha256,
                point_count, stress_convention, strain_method, peak_stress_mpa,
                extractor_version, feature_params_json
            ) VALUES
                ('c_legacy', 'rec_eng_legacy', 'public_curve_only', 'legacy.csv', ?, 50,
                 'engineering', 'unknown', 80.0, 'curve_extract_v1', '{}'),
                ('c_true', 'rec_true_ok', 'public_curve_only', 'true.csv', ?, 50,
                 'true', 'extensometer', 500.0, 'curve_extract_v2',
                 '{"static_toughness_mj_m3": 999.0, "static_toughness_strain_span": 0.05}')
            """,
            ("a" * 64, "b" * 64),
        )

    rep_ok = run_audit(db, results_dir=empty_res)
    assert rep_ok.passed
    soft_check = next(c for c in rep_ok.checks if c.name == "scalar_physics_soft_warnings")
    assert soft_check.passed
    assert "sb_soft: yield_to_modulus_out_of_window" in soft_check.detail

    # 注入违背规则 1/2 的标量记录、含超大整数 10**309 的标量记录、显式横梁标量记录，
    # 以及违背规则 3（超界 / 峰值冲突 / 显式 null / 空列 peak_stress_mpa / 合法省略冗余 JSON 峰值）的工程曲线记录
    with sqlite_session(db) as conn:
        conn.execute(
            """
            INSERT INTO experiment_records(record_id, dataset_id, batch_id, source_record_id,
                data_modality, origin, material_class, strain_method) VALUES
                ('rec_eng_conflict', 'ds_c', 'b_c', 'conflict.csv', 'public_curve_only', 'public_dataset', '金属', 'extensometer'),
                ('rec_eng_null', 'ds_c', 'b_c', 'null.csv', 'public_curve_only', 'public_dataset', '金属', 'extensometer'),
                ('rec_eng_null_jpeak', 'ds_c', 'b_c', 'null_jp.csv', 'public_curve_only', 'public_dataset', '金属', 'extensometer'),
                ('rec_eng_empty_col', 'ds_c', 'b_c', 'empty_col.csv', 'public_curve_only', 'public_dataset', '金属', 'extensometer'),
                ('rec_eng_omit_jpeak', 'ds_c', 'b_c', 'omit_jp.csv', 'public_curve_only', 'public_dataset', '金属', 'extensometer')
            """
        )
        conn.execute(
            """
            INSERT INTO scalar_benchmarks(
                benchmark_id, dataset_id, batch_id, source_row_id, material_class,
                process_params_json, reported_metrics_json, raw_row_json
            ) VALUES
                ('sb_crosshead_ok', 'ds_s', 'b_s', '1b', '金属',
                 '{"t":23}', '{"rp02_mpa":400,"modulus_mpa":200,"strain_method":"crosshead_displacement"}', '{"id":"1b"}'),
                ('sb_overflow', 'ds_s', 'b_s', '1c', '金属',
                 '{"t":23}', ?, '{"id":"1c"}'),
                ('sb_bad', 'ds_s', 'b_s', '2', '金属',
                 '{"t":23}', '{"rp02_mpa":600,"rm_mpa":500,"z_ratio":1.0}', '{"id":2}')
            """,
            (f'{{"rm_mpa": {10**309}}}',),
        )
        conn.execute(
            """
            INSERT INTO curve_records(
                curve_id, record_id, data_modality, source_file_rel, file_sha256,
                point_count, stress_convention, strain_method, peak_stress_mpa,
                extractor_version, feature_params_json
            ) VALUES
                ('c_bad_ut', 'rec_eng_bad', 'public_curve_only', 'bad.csv', ?, 50,
                 'engineering', 'extensometer', 100.0, 'curve_extract_v2',
                 '{"static_toughness_mj_m3": 9.0, "static_toughness_strain_span": 0.05, "static_toughness_peak_stress_clamped_mpa": 100.0}'),
                ('c_conflict_peak', 'rec_eng_conflict', 'public_curve_only', 'conflict.csv', ?, 50,
                 'engineering', 'extensometer', 100.0, 'curve_extract_v2',
                 '{"static_toughness_mj_m3": 9.0, "static_toughness_strain_span": 0.05, "static_toughness_peak_stress_clamped_mpa": 200.0}'),
                ('c_null_ut', 'rec_eng_null', 'public_curve_only', 'null.csv', ?, 50,
                 'engineering', 'extensometer', 100.0, 'curve_extract_v2',
                 '{"static_toughness_mj_m3": null}'),
                ('c_null_jpeak', 'rec_eng_null_jpeak', 'public_curve_only', 'null_jp.csv', ?, 50,
                 'engineering', 'extensometer', 100.0, 'curve_extract_v2',
                 '{"static_toughness_mj_m3": 4.0, "static_toughness_strain_span": 0.05, "static_toughness_peak_stress_clamped_mpa": null}'),
                ('c_empty_col', 'rec_eng_empty_col', 'public_curve_only', 'empty_col.csv', ?, 50,
                 'engineering', 'extensometer', NULL, 'curve_extract_v2',
                 '{"static_toughness_mj_m3": 9.0, "static_toughness_strain_span": 0.05, "static_toughness_peak_stress_clamped_mpa": 200.0}'),
                ('c_omit_jpeak_ok', 'rec_eng_omit_jpeak', 'public_curve_only', 'omit_jp.csv', ?, 50,
                 'engineering', 'extensometer', 100.0, 'curve_extract_v2',
                 '{"static_toughness_mj_m3": 4.0, "static_toughness_strain_span": 0.05}')
            """,
            ("c" * 64, "d" * 64, "e" * 64, "f" * 64, "1" * 64, "2" * 64),
        )

    rep_bad = run_audit(db, results_dir=empty_res)
    assert not rep_bad.passed
    failed_map = {c.name: c.detail for c in rep_bad.checks if not c.passed}
    assert set(failed_map) == {"scalar_physics_constraints", "curve_toughness_bounds"}
    assert "sb_crosshead_ok" not in failed_map["scalar_physics_constraints"]
    assert "sb_overflow: invalid_metric_value" in failed_map["scalar_physics_constraints"]
    assert "sb_bad: yield_exceeds_tensile_strength" in failed_map["scalar_physics_constraints"]
    assert "sb_bad: reduction_of_area_out_of_bounds" in failed_map["scalar_physics_constraints"]
    assert "c_omit_jpeak_ok" not in failed_map["curve_toughness_bounds"]
    # c_conflict_peak 同时触发峰值冲突与韧度越界（2 条发现），累计 6 条发现 -> 展示前 5 条 + (+1 more)
    for bad_cid in ("c_bad_ut", "c_conflict_peak", "c_empty_col", "c_null_jpeak"):
        assert bad_cid in failed_map["curve_toughness_bounds"]
    assert failed_map["curve_toughness_bounds"].endswith("(+1 more)")

    # 单独删除其余违背曲线，确认 c_null_ut 独立触发 curve_toughness_bounds 失败；
    # 再验证审计同样拦截非纯标距应变通道落盘的 static_toughness_mj_m3
    with sqlite_session(db) as conn:
        conn.execute(
            "DELETE FROM curve_records WHERE curve_id IN ('c_bad_ut', 'c_conflict_peak', 'c_empty_col', 'c_null_jpeak')"
        )
    rep_null_only = run_audit(db, results_dir=empty_res)
    null_detail = next(c.detail for c in rep_null_only.checks if c.name == "curve_toughness_bounds")
    assert "c_null_ut" in null_detail and "null" in null_detail

    with sqlite_session(db) as conn:
        conn.execute("DELETE FROM curve_records WHERE curve_id='c_null_ut'")
        conn.execute(
            """
            UPDATE curve_records
               SET feature_params_json='{"static_toughness_mj_m3": 1.5, "static_toughness_strain_span": 0.05}'
             WHERE curve_id='c_legacy'
            """
        )
    rep_non_gauge = run_audit(db, results_dir=empty_res)
    assert not rep_non_gauge.passed
    ng_detail = next(c.detail for c in rep_non_gauge.checks if c.name == "curve_toughness_bounds")
    assert "c_legacy" in ng_detail and "非纯标距应变通道" in ng_detail

    # 审计同样拦截：非工程口径 + 非纯标距通道声明材料静力韧度、以及显式未确认断裂声明材料静力韧度
    with sqlite_session(db) as conn:
        conn.execute("UPDATE curve_records SET feature_params_json='{}' WHERE curve_id='c_legacy'")
        conn.execute(
            """
            INSERT INTO experiment_records(record_id, dataset_id, batch_id, source_record_id,
                data_modality, origin, material_class, strain_method) VALUES
                ('rec_true_ch', 'ds_c', 'b_c', 'true_ch.csv', 'public_curve_only', 'public_dataset', '金属', 'crosshead_displacement'),
                ('rec_unconf', 'ds_c', 'b_c', 'unconf.csv', 'public_curve_only', 'public_dataset', '金属', 'extensometer')
            """
        )
        conn.execute(
            """
            INSERT INTO curve_records(
                curve_id, record_id, data_modality, source_file_rel, file_sha256,
                point_count, stress_convention, strain_method, peak_stress_mpa,
                extractor_version, feature_params_json
            ) VALUES
                ('c_true_ch', 'rec_true_ch', 'public_curve_only', 'true_ch.csv', ?, 50,
                 'true', 'crosshead_displacement', 100.0, 'curve_extract_v2',
                 '{"static_toughness_mj_m3": 1.5}'),
                ('c_unconf', 'rec_unconf', 'public_curve_only', 'unconf.csv', ?, 50,
                 'engineering', 'extensometer', 100.0, 'curve_extract_v2',
                 '{"fracture_confirmed": false, "static_toughness_mj_m3": 1.5, "static_toughness_strain_span": 0.02}')
            """,
            ("3" * 64, "4" * 64),
        )
    rep_strict_gate = run_audit(db, results_dir=empty_res)
    assert not rep_strict_gate.passed
    sg_detail = next(c.detail for c in rep_strict_gate.checks if c.name == "curve_toughness_bounds")
    assert "c_true_ch" in sg_detail and "c_unconf" in sg_detail

    # 流式审计样本上限：插入 5 条额外违背标量（累计 8 条错误发现）-> 仅展示 5 条且后缀为 (+3 more)
    with sqlite_session(db) as conn:
        for i in range(5):
            conn.execute(
                """
                INSERT INTO scalar_benchmarks(
                    benchmark_id, dataset_id, batch_id, source_row_id, material_class,
                    process_params_json, reported_metrics_json, raw_row_json
                ) VALUES (?, 'ds_s', 'b_s', ?, '金属', '{"t":23}', '{"z_ratio":1.0}', '{}')
                """,
                (f"sb_extra_{i}", f"ex_{i}"),
            )
    rep_many = run_audit(db, results_dir=empty_res)
    sc_detail = next(c.detail for c in rep_many.checks if c.name == "scalar_physics_constraints")
    assert len(sc_detail.split("; ")) == 5
    assert sc_detail.endswith("(+3 more)")


def test_scalar_ingest_cli_blocks_hard_physics_violation_and_allows_soft_warning(
    tmp_path: Path,
) -> None:
    runner = CliRunner()
    db = tmp_path / "scalar_cli.db"
    cfg_path = tmp_path / "scalar_metal.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "dataset_id": "metal.scalar.test",
                "name": "Metal scalar test",
                "origin": "public_dataset",
                "source_uri": "https://example.org/metal-scalar",
                "material_class": "金属",
                "process_param_columns": {"temperature_c": {"source_column": "temp"}},
                "metric_columns": {
                    "rp02_mpa": {"source_column": "rp02"},
                    "rm_mpa": {"source_column": "rm"},
                    "youngs_modulus_gpa": {"source_column": "e_gpa"},
                    "ag_pct": {"source_column": "ag"},
                    "elongation_after_fracture_pct": {"source_column": "a"},
                    "reduction_of_area_pct": {"source_column": "z"},
                },
            }
        ),
        encoding="utf-8",
    )
    csv_path = tmp_path / "table.csv"

    # 1) 硬违背（rp02 > rm）必须阻断入库且零脏数据
    csv_path.write_text("temp,rp02,rm,e_gpa,ag,a,z\n23,600,500,200,10,18,50\n", encoding="utf-8")
    res_bad = runner.invoke(
        app, ["ingest", "scalar", "--config", str(cfg_path), "--file", str(csv_path), "--db", str(db)]
    )
    assert res_bad.exit_code != 0
    with sqlite_session(db, readonly=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM scalar_benchmarks").fetchone()[0] == 0

    # 2) 合法行 + 非极端软告警行（金属 ratio=0.04 超出 [2e-4, 2.5e-2] 但 <= 0.5）可入库并通过 audit
    csv_path.write_text(
        "temp,rp02,rm,e_gpa,ag,a,z\n"
        "23,350,520,200,10,18,50\n"
        "23,400,520,10,8,15,40\n",
        encoding="utf-8",
    )
    res_ok = runner.invoke(
        app, ["ingest", "scalar", "--config", str(cfg_path), "--file", str(csv_path), "--db", str(db)]
    )
    assert res_ok.exit_code == 0, res_ok.output
    with sqlite_session(db, readonly=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM scalar_benchmarks").fetchone()[0] == 2
    empty_res = tmp_path / "res"
    empty_res.mkdir()
    audit_rep = run_audit(db, results_dir=empty_res)
    assert audit_rep.passed
    soft = next(c for c in audit_rep.checks if c.name == "scalar_physics_soft_warnings")
    assert "yield_to_modulus_out_of_window" in soft.detail

    # 3) 超大整数 10**309（value_type="int"）在 CLI 导入被干净拒绝，绝不抛出未捕获 OverflowError
    overflow_cfg = tmp_path / "scalar_overflow.yaml"
    overflow_cfg.write_text(
        yaml.safe_dump(
            {
                "dataset_id": "metal.scalar.overflow",
                "name": "Overflow test",
                "origin": "public_dataset",
                "source_uri": "https://example.org/overflow",
                "material_class": "金属",
                "process_param_columns": {"temperature_c": {"source_column": "temp"}},
                "metric_columns": {
                    "rm_mpa": {"source_column": "rm", "value_type": "int"},
                },
            }
        ),
        encoding="utf-8",
    )
    overflow_csv = tmp_path / "overflow.csv"
    overflow_csv.write_text(f"temp,rm\n23,{10**309}\n", encoding="utf-8")
    db_ov = tmp_path / "ov.db"
    res_ov = runner.invoke(
        app,
        ["ingest", "scalar", "--config", str(overflow_cfg), "--file", str(overflow_csv), "--db", str(db_ov)],
    )
    assert res_ov.exit_code != 0
    assert not isinstance(res_ov.exception, OverflowError)
    with sqlite_session(db_ov, readonly=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM scalar_benchmarks").fetchone()[0] == 0


@pytest.mark.curves
def test_v1_to_v2_upgrade_recomputes_replaces_stale_auto_flags_and_preserves_human_verdict(
    tmp_path: Path,
) -> None:
    pytest.importorskip("numpy")
    runner = CliRunner()
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    db = tmp_path / "upgrade.db"
    fractured_curve = (
        "strain,stress\n"
        "0.0005,1.75\n0.0010,3.50\n0.0015,5.25\n0.0020,7.00\n0.0025,8.75\n"
        "0.0300,98.0\n0.0600,72.0\n0.0700,0.0\n"
    )
    cfg_path = tmp_path / "peek.yaml"
    peek_up_cfg = yaml.safe_load(PEEK_CFG.read_bytes())
    peek_up_cfg["extraction"]["fracture_confirmations"] = [
        _confirm_spec("s1.csv", fractured_curve),
        _confirm_spec("s2.csv", fractured_curve),
    ]
    cfg_path.write_text(yaml.safe_dump(peek_up_cfg), encoding="utf-8")
    (inputs / "s1.csv").write_text(fractured_curve, encoding="utf-8")
    (inputs / "s2.csv").write_text(fractured_curve, encoding="utf-8")
    args = [
        "ingest",
        "curves",
        "--config",
        str(cfg_path),
        "--input-dir",
        str(inputs),
        "--channels-dir",
        str(tmp_path / "channels"),
        "--db",
        str(db),
    ]
    # 首次以 v2 导入并模拟将其降级为历史 v1 批次状态 + 写入旧标旗、独立标旗与人工结论
    first = json.loads(runner.invoke(app, args).output)
    assert not first["skipped_noop"]
    rid1 = "zenodo.15462543::s1.csv"
    rid2 = "zenodo.15462543::s2.csv"
    runner.invoke(
        app,
        [
            "review",
            "decide",
            rid1,
            "--verdict",
            "valid",
            "--reviewer",
            "human_tester",
            "--rationale",
            "confirmed",
            "--db",
            str(db),
        ],
    )
    with sqlite_session(db) as conn:
        conn.execute("UPDATE ingest_batches SET importer_version='curve_ingest_v1'")
        conn.execute(
            "UPDATE curve_records SET extractor_version='curve_extract_v1', feature_params_json='{}'"
        )
        conn.execute(
            """
            INSERT INTO validity_reviews(
                review_id, record_id, entry_kind, flag_code, rule_version, rationale
            ) VALUES
                ('old_v1_flag_1', ?, 'auto_flag', 'curve_low_linear_r2', 'curve_rules_v1', 'stale v1'),
                ('other_ext_flag_1', ?, 'auto_flag', 'external_check', 'curve-rules-v1', 'independent rule'),
                ('old_v1_flag_2', ?, 'auto_flag', 'curve_low_linear_r2', 'curve_rules_v1', 'stale v1 only')
            """,
            (rid1, rid1, rid2),
        )
        conn.execute("UPDATE experiment_records SET auto_review_status='review_required'")

    # 原样重跑：触发重算（非 no-op），仅清理白名单中的旧 curve_rules_v1；
    # s1 保留独立标旗 -> 必须维持 review_required 且出现在默认 tkb review list 中；
    # s2 仅含被淘汰的 curve_rules_v1 -> 清理后转为 pass_preliminary。
    upgraded = json.loads(runner.invoke(app, args).output)
    assert not upgraded["skipped_noop"]
    with sqlite_session(db, readonly=True) as conn:
        c1 = conn.execute(
            "SELECT extractor_version, feature_params_json FROM curve_records WHERE record_id=?",
            (rid1,),
        ).fetchone()
        assert c1["extractor_version"] == "curve_extract_v2"
        assert "static_toughness_mj_m3" in json.loads(c1["feature_params_json"])
        statuses = dict(
            conn.execute("SELECT record_id, auto_review_status FROM experiment_records").fetchall()
        )
        assert statuses[rid1] == "review_required"
        assert statuses[rid2] == "pass_preliminary"
        reviews_1 = conn.execute(
            "SELECT review_id, entry_kind, flag_code, rule_version, human_verdict "
            "FROM validity_reviews WHERE record_id=? ORDER BY review_id",
            (rid1,),
        ).fetchall()
        assert {(r["entry_kind"], r["rule_version"], r["human_verdict"]) for r in reviews_1} == {
            ("auto_flag", "curve-rules-v1", None),
            ("human_verdict", None, "valid"),
        }
    review_queue = json.loads(runner.invoke(app, ["review", "list", "--db", str(db), "--json"]).output)
    assert [r["record_id"] for r in review_queue["records"]] == [rid1]

    # 再次原样重跑（v2 -> v2）：命中 no-op
    again = json.loads(runner.invoke(app, args).output)
    assert again["skipped_noop"]

    # 标量表 v1 -> v2 同输入重跑必须触发重新校验而非命中旧 v1 no-op
    sc_cfg = tmp_path / "sc.yaml"
    sc_cfg.write_text(
        yaml.safe_dump(
            {
                "dataset_id": "metal.upgrade.scalar",
                "name": "Scalar upgrade",
                "origin": "public_dataset",
                "source_uri": "https://example.org/scalar-upgrade",
                "material_class": "金属",
                "process_param_columns": {"temperature_c": {"source_column": "temp"}},
                "metric_columns": {
                    "rp02_mpa": {"source_column": "rp02"},
                    "rm_mpa": {"source_column": "rm"},
                },
            }
        ),
        encoding="utf-8",
    )
    sc_csv = tmp_path / "sc.csv"
    sc_csv.write_text("temp,rp02,rm\n23,350,500\n", encoding="utf-8")
    sc_db = tmp_path / "sc_upgrade.db"
    sc_args = ["ingest", "scalar", "--config", str(sc_cfg), "--file", str(sc_csv), "--db", str(sc_db), "--json"]
    assert not json.loads(runner.invoke(app, sc_args).output)["skipped_noop"]
    with sqlite_session(sc_db) as conn:
        conn.execute("UPDATE ingest_batches SET importer_version='scalar_table_v1'")
    assert not json.loads(runner.invoke(app, sc_args).output)["skipped_noop"]
    assert json.loads(runner.invoke(app, sc_args).output)["skipped_noop"]


@pytest.mark.curves
def test_v1_to_v2_upgrade_protects_approved_kg_assertion_until_explicit_opt_in(
    tmp_path: Path,
) -> None:
    pytest.importorskip("numpy")
    from tensile_kb.kg.store import fetch_approved_kg_snapshot, import_kg_snapshot
    from tensile_kb.review import compute_experiment_evidence_sha256

    runner = CliRunner()
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    db = tmp_path / "kg_upgrade.db"
    k1_curve = (
        "strain,stress\n"
        "0.0005,1.75\n0.0010,3.50\n0.0015,5.25\n0.0020,7.00\n0.0025,8.75\n"
        "0.0300,98.0\n0.0600,72.0\n0.0700,0.0\n"
    )
    cfg_path = tmp_path / "peek.yaml"
    peek_up_cfg = yaml.safe_load(PEEK_CFG.read_bytes())
    peek_up_cfg["extraction"]["fracture_confirmations"] = [_confirm_spec("k1.csv", k1_curve)]
    cfg_path.write_text(yaml.safe_dump(peek_up_cfg), encoding="utf-8")
    (inputs / "k1.csv").write_text(k1_curve, encoding="utf-8")
    args = [
        "ingest",
        "curves",
        "--config",
        str(cfg_path),
        "--input-dir",
        str(inputs),
        "--channels-dir",
        str(tmp_path / "channels"),
        "--db",
        str(db),
    ]
    assert runner.invoke(app, args).exit_code == 0
    rid = "zenodo.15462543::k1.csv"

    # 模拟历史 v1 曲线完成人工审核并发布绑定证据哈希的已审批实验观察 KG 断言
    with sqlite_session(db) as conn:
        conn.execute("UPDATE ingest_batches SET importer_version='curve_ingest_v1'")
        conn.execute(
            "UPDATE curve_records SET extractor_version='curve_extract_v1', feature_params_json='{}'"
        )
    res_dec = runner.invoke(
        app,
        [
            "review",
            "decide",
            rid,
            "--verdict",
            "valid",
            "--reviewer",
            "alice",
            "--rationale",
            "v1 verified",
            "--db",
            str(db),
        ],
    )
    assert res_dec.exit_code == 0, res_dec.output
    with sqlite_session(db, readonly=True) as conn:
        sha_v1 = compute_experiment_evidence_sha256(conn, rid)
        assert sha_v1 is not None

    kg_file = tmp_path / "kg.yaml"

    def _write_kg(ev_sha: str) -> None:
        kg_file.write_text(
            yaml.safe_dump(
                {
                    "entities": [
                        {"entity_id": "e_peek", "category": "material_process", "canonical_name": "PEEK"},
                        {"entity_id": "e_peak", "category": "curve_feature", "canonical_name": "peak_98"},
                    ],
                    "assertions": [
                        {
                            "assertion_id": "a_obs_1",
                            "subject_id": "e_peek",
                            "predicate": "exhibits_feature",
                            "object_id": "e_peak",
                            "assertion_kind": "experimental_observation",
                            "experiment_record_id": rid,
                            "record_origin": "public_dataset",
                            "evidence_locator": "k1.csv",
                            "evidence_quote": "peak 98 MPa",
                            "qualifiers": {"experiment_evidence_sha256": ev_sha},
                            "review_status": "human_approved",
                            "reviewer": "alice",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

    _write_kg(sha_v1)
    import_kg_snapshot(db, kg_file)
    with sqlite_session(db, readonly=True) as conn:
        assert [a["assertion_id"] for a in fetch_approved_kg_snapshot(conn)["assertions"]] == ["a_obs_1"]

    # 1) 普通同源重跑必须 fail-closed，绝不静默重算导致已审批 KG 断言退出图谱投影
    res_blocked = runner.invoke(app, args)
    assert res_blocked.exit_code != 0
    with sqlite_session(db, readonly=True) as conn:
        assert (
            conn.execute("SELECT extractor_version FROM curve_records WHERE record_id=?", (rid,)).fetchone()[0]
            == "curve_extract_v1"
        )
        assert [a["assertion_id"] for a in fetch_approved_kg_snapshot(conn)["assertions"]] == ["a_obs_1"]

    # 2) 显式传入 --allow-reextract-approved-kg 后升级至 v2，绝不自动重签人工证据（投影暂扣待复审）
    res_opt_in = runner.invoke(app, [*args, "--allow-reextract-approved-kg"])
    assert res_opt_in.exit_code == 0, res_opt_in.output
    with sqlite_session(db, readonly=True) as conn:
        assert (
            conn.execute("SELECT extractor_version FROM curve_records WHERE record_id=?", (rid,)).fetchone()[0]
            == "curve_extract_v2"
        )
        assert fetch_approved_kg_snapshot(conn)["assertions"] == []
        sha_v2 = compute_experiment_evidence_sha256(conn, rid)
        assert sha_v2 and sha_v2 != sha_v1

    # 3) 人工重新复审并重签图谱快照后，已审批断言恢复进入投影
    assert (
        runner.invoke(
            app,
            [
                "review",
                "decide",
                rid,
                "--verdict",
                "valid",
                "--reviewer",
                "alice",
                "--rationale",
                "v2 re-verified",
                "--db",
                str(db),
            ],
        ).exit_code
        == 0
    )
    _write_kg(sha_v2)
    import_kg_snapshot(db, kg_file)
    with sqlite_session(db, readonly=True) as conn:
        assert [a["assertion_id"] for a in fetch_approved_kg_snapshot(conn)["assertions"]] == ["a_obs_1"]
