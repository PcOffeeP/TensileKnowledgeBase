from tensile_kb.domain.enums import CurveAutoFlagCode as Flag
from tensile_kb.domain.mechanics import (
    GAUGE_STRAIN_METHODS,
    assess_true_stress_conversion_eligibility,
    compute_engineering_static_toughness,
    evaluate_yield_to_modulus,
)

EXTRACTOR_VERSION = "curve_extract_v2"
CURVE_RULE_VERSION = "curve_rules_v2"
MANAGED_CURVE_RULE_VERSIONS: tuple[str, ...] = ("curve_rules_v1", CURVE_RULE_VERSION)
OFFSET_YIELD_STRAIN = 0.002


def _drops(signal, peak_index, minimum):
    """Count an excursion once, using its deepest trough before recovery."""
    peak = signal[peak_index]
    if peak <= 0:
        return []
    # Clamp post-fracture load-cell negative undershoot to 0 before thresholding so
    # sub-zero ringing cannot create bogus zero-ratio drop events.
    clamped = [max(v, 0.0) for v in signal]
    high = clamped[0]
    events = []
    active = False
    for i in range(1, len(clamped)):
        value = clamped[i]
        if active and value > clamped[i - 1]:
            ratio = min(1.0, max(0.0, (high - clamped[i - 1]) / peak))
            events.append((i - 1, ratio))
            high = value
            active = False
        high = max(high, value)
        if high - value >= minimum * peak:
            active = True
    if active:
        ratio = min(1.0, max(0.0, (high - clamped[-1]) / peak))
        events.append((len(clamped) - 1, ratio))
    return events


def _estimate_offset_yield_02(pre_peak_rows, slope, intercept, min_strain):
    """基于拟合直线斜率与截距，在最大力点之前估算 0.2% 残余应变偏置屈服应力."""
    if slope <= 0:
        return None
    pts = [
        (r["strain"], r["stress_mpa"])
        for r in pre_peak_rows
        if "strain" in r and "stress_mpa" in r and r["strain"] >= min_strain
    ]
    if len(pts) < 2:
        return None
    prev_e, prev_s = pts[0]
    prev_diff = prev_s - (slope * (prev_e - OFFSET_YIELD_STRAIN) + intercept)
    for cur_e, cur_s in pts[1:]:
        cur_diff = cur_s - (slope * (cur_e - OFFSET_YIELD_STRAIN) + intercept)
        # 仅在严格前进加载段（cur_e > prev_e）识别 0.2% 偏置交点，防止恒应变跌落或回退段制造伪屈服。
        if cur_e > prev_e and prev_diff > 0.0 >= cur_diff and cur_diff != prev_diff:
            frac = prev_diff / (prev_diff - cur_diff)
            e_cross = prev_e + frac * (cur_e - prev_e)
            s_cross = prev_s + frac * (cur_s - prev_s)
            if e_cross > OFFSET_YIELD_STRAIN and s_cross > 0.0:
                return float(s_cross)
        prev_e, prev_s, prev_diff = cur_e, cur_s, cur_diff
    return None


def extract_curve_features(
    rows,
    cfg,
    *,
    source_file_rel: str | None = None,
    file_sha256: str | None = None,
    source_sheet: str | None = None,
):
    import numpy as np

    params = cfg.extraction.model_dump(mode="json")
    has_strain = "strain" in rows[0]
    has_stress = "stress_mpa" in rows[0]
    has_load = "load_n" in rows[0]
    paired_for_true = (
        [
            (r["strain"], r["stress_mpa"], r.get("load_n"))
            for r in rows
            if "strain" in r and "stress_mpa" in r
        ]
        if has_strain and has_stress and cfg.stress_convention != "load_only"
        else None
    )
    loads_for_true = (
        [ld for _, _, ld in paired_for_true]
        if paired_for_true is not None and has_load and all(ld is not None for _, _, ld in paired_for_true)
        else None
    )
    eligible, eligible_reason, boundary = assess_true_stress_conversion_eligibility(
        cfg.stress_convention,
        cfg.material_class,
        strain_method=cfg.strain_method,
        has_strain=has_strain,
        has_stress=has_stress and cfg.stress_convention != "load_only",
        strains=[e for e, _, _ in paired_for_true] if paired_for_true is not None else None,
        stresses=[s for _, s, _ in paired_for_true] if paired_for_true is not None else None,
        loads_n=loads_for_true,
    )
    params.update(
        true_stress_conversion_eligible=eligible,
        true_stress_conversion_reason=eligible_reason,
        **boundary,
    )
    features = {
        "feature_params": params,
        "linear_slope_mpa": None,
        "linear_r2": None,
        "slope_strain_range": None,
        "slope_point_count": None,
        "peak_stress_mpa": None,
        "strain_at_peak": None,
        "slope_is_apparent_crosshead": False,
        "load_drop_count": None,
        "max_drop_ratio": None,
    }
    flags = []
    drop_key = (
        "load_n"
        if "load_n" in rows[0]
        else ("stress_mpa" if has_stress and cfg.stress_convention != "load_only" else None)
    )
    if drop_key is not None:
        drop_signal = [r[drop_key] for r in rows]
        drop_peak = int(np.argmax(drop_signal))
        events = _drops(drop_signal, drop_peak, cfg.extraction.load_drop_min_ratio)
        pre = [ratio for i, ratio in events if i < drop_peak]
        params.update(
            load_drop_channel="load_n" if drop_key == "load_n" else "stress_mpa_proxy",
            pre_peak_drop_count=len(pre),
            post_peak_drop_count=len(events) - len(pre),
            max_pre_peak_drop_ratio=max(pre, default=None),
        )
        features.update(
            load_drop_count=len(events), max_drop_ratio=max((r for _, r in events), default=None)
        )
        if pre and max(pre) >= cfg.extraction.pre_peak_slip_drop_ratio:
            flags.append(Flag.PRE_PEAK_LOAD_DROP)
    if cfg.stress_convention == "load_only":
        params["peak_load_n"] = max((r["load_n"] for r in rows if "load_n" in r), default=None)
        return features, flags
    if not has_stress:
        return features, flags
    stress_signal = [r["stress_mpa"] for r in rows]
    peak = int(np.argmax(stress_signal))
    features.update(peak_stress_mpa=stress_signal[peak], strain_at_peak=rows[peak].get("strain"))

    # 规则 3：仅限 engineering 应力口径计算能量积分；材料静力韧度 static_toughness_mj_m3 仅在
    # 纯标距应变通道（dic_2d/extensometer）、逐试样独立断裂确认（source_file_rel 命中
    # fracture_confirmed_files）且存在非卸载失载点时在断裂边界截断写入；
    # 其余情况仅保留明确标注的区间/表观能量 recorded_interval_energy_mj_m3。
    if cfg.stress_convention == "engineering" and has_strain:
        paired_strain = [r["strain"] for r in rows if "strain" in r and "stress_mpa" in r]
        paired_stress = [r["stress_mpa"] for r in rows if "strain" in r and "stress_mpa" in r]
        if len(paired_strain) >= 2:
            is_pure_gauge = str(cfg.strain_method) in GAUGE_STRAIN_METHODS
            confirmations = getattr(cfg.extraction, "fracture_confirmations", ()) or ()
            specimen_fracture_confirmed = (
                source_file_rel is not None
                and file_sha256 is not None
                and any(
                    spec.source_file_rel == source_file_rel
                    and spec.file_sha256 == file_sha256
                    and spec.source_sheet == source_sheet
                    for spec in confirmations
                )
            )
            toughness = compute_engineering_static_toughness(
                paired_strain,
                paired_stress,
                fracture_confirmed=specimen_fracture_confirmed and is_pure_gauge,
            )
            params.update(
                static_toughness_method=toughness.method,
                static_toughness_strain_span=toughness.strain_span,
                recorded_interval_strain_span=toughness.recorded_interval_strain_span,
                static_toughness_peak_stress_clamped_mpa=toughness.peak_stress_clamped_mpa,
                static_toughness_backstep_points_skipped=toughness.skipped_backstep_points,
                static_toughness_fracture_drop_observed=toughness.fracture_drop_observed,
                specimen_fracture_confirmed=specimen_fracture_confirmed,
                energy_integral_is_apparent_non_gauge=not is_pure_gauge,
            )
            if toughness.recorded_interval_energy_mj_m3 is not None:
                params.update(
                    recorded_interval_energy_mj_m3=toughness.recorded_interval_energy_mj_m3,
                    recorded_interval_upper_bound_mj_m3=toughness.recorded_interval_upper_bound_mj_m3,
                )
            if toughness.toughness_mj_m3 is not None:
                params.update(
                    static_toughness_mj_m3=toughness.toughness_mj_m3,
                    static_toughness_upper_bound_mj_m3=toughness.upper_bound_mj_m3,
                    static_toughness_fracture_index=toughness.fracture_index,
                )
            elif not is_pure_gauge and toughness.recorded_interval_energy_mj_m3 is not None:
                params["static_toughness_skip_reason"] = "strain_method_not_pure_gauge"
            else:
                params["static_toughness_skip_reason"] = toughness.skip_reason

    interval = cfg.extraction.strain_range
    if interval:
        points = [
            (r["strain"], r["stress_mpa"])
            for r in rows[: peak + 1]
            if "strain" in r and interval[0] <= r["strain"] <= interval[1]
        ]
        if len(points) < cfg.extraction.min_fit_points:
            flags.append(Flag.INSUFFICIENT_FIT_POINTS)
        else:
            x, y = np.array(points).T
            dx, dy = x - x.mean(), y - y.mean()
            if np.ptp(x) > 0:
                slope = float((dx @ dy) / (dx @ dx))
                intercept = float(y.mean() - slope * x.mean())
                residual = dy - slope * dx
                r2 = (
                    float(np.clip(1 - (residual @ residual) / (dy @ dy), 0, 1))
                    if np.ptp(y) > 0
                    else 1.0
                )
                apparent = cfg.strain_method in {"crosshead_displacement", "unknown"}
                features.update(
                    linear_slope_mpa=slope,
                    linear_r2=r2,
                    slope_strain_range=interval,
                    slope_point_count=len(x),
                    slope_is_apparent_crosshead=apparent,
                )
                if r2 < cfg.extraction.min_linear_r2:
                    flags.append(Flag.LOW_LINEAR_R2)

                # 规则 5：sigma_y / E 数量级软标旗联动
                # 仅在纯标距应变通道（dic_2d/extensometer）、有效弹性拟合（r2 达标且斜率 > 0）
                # 且检出真实 0.2% 偏置屈服点时启用，绝不用横梁/混合斜率或峰值应力冒充。
                if apparent:
                    params["yield_to_modulus_skip_reason"] = "apparent_crosshead_slope"
                elif str(cfg.strain_method) not in GAUGE_STRAIN_METHODS:
                    params["yield_to_modulus_skip_reason"] = "strain_method_not_pure_gauge"
                elif r2 < cfg.extraction.min_linear_r2:
                    params["yield_to_modulus_skip_reason"] = "low_linear_r2"
                elif slope <= 0.0:
                    params["yield_to_modulus_skip_reason"] = "non_positive_linear_slope"
                else:
                    offset_yield = _estimate_offset_yield_02(
                        rows[: peak + 1], slope, intercept, interval[0]
                    )
                    peak_stress = features["peak_stress_mpa"]
                    if offset_yield is None or (
                        peak_stress is not None and offset_yield > peak_stress
                    ):
                        params["yield_to_modulus_skip_reason"] = "no_offset_yield_detected"
                    else:
                        params["offset_yield_02_mpa"] = offset_yield
                        ym = evaluate_yield_to_modulus(
                            offset_yield, slope, material_class=cfg.material_class
                        )
                        params.update(
                            yield_to_modulus_ratio=ym.ratio,
                            yield_to_modulus_stress_mpa=offset_yield,
                            yield_to_modulus_stress_source="offset_yield_02_mpa",
                            yield_to_modulus_status=ym.status,
                        )
                        if ym.expected_window is not None:
                            params["yield_to_modulus_expected_window"] = list(ym.expected_window)
                        if ym.status == "extreme_unit_mismatch":
                            flags.append(Flag.YIELD_TO_MODULUS_UNIT_MISMATCH)
                        elif ym.status == "out_of_material_window":
                            flags.append(Flag.YIELD_TO_MODULUS_ANOMALY)
            else:
                params["slope_skip_reason"] = "zero_strain_variance"
                flags.append(Flag.INSUFFICIENT_FIT_POINTS)
    return features, flags
