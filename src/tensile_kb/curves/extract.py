from tensile_kb.domain.enums import CurveAutoFlagCode as Flag

EXTRACTOR_VERSION = "curve_extract_v1"
CURVE_RULE_VERSION = "curve_rules_v1"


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


def extract_curve_features(rows, cfg):
    import numpy as np

    params = cfg.extraction.model_dump(mode="json")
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
        else ("stress_mpa" if "stress_mpa" in rows[0] and cfg.stress_convention != "load_only" else None)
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
    if "stress_mpa" not in rows[0]:
        return features, flags
    stress_signal = [r["stress_mpa"] for r in rows]
    peak = int(np.argmax(stress_signal))
    features.update(peak_stress_mpa=stress_signal[peak], strain_at_peak=rows[peak].get("strain"))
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
                residual = dy - slope * dx
                r2 = (
                    float(np.clip(1 - (residual @ residual) / (dy @ dy), 0, 1))
                    if np.ptp(y) > 0
                    else 1.0
                )
                features.update(
                    linear_slope_mpa=slope,
                    linear_r2=r2,
                    slope_strain_range=interval,
                    slope_point_count=len(x),
                    slope_is_apparent_crosshead=cfg.strain_method
                    in {"crosshead_displacement", "unknown"},
                )
                if r2 < cfg.extraction.min_linear_r2:
                    flags.append(Flag.LOW_LINEAR_R2)
            else:
                params["slope_skip_reason"] = "zero_strain_variance"
                flags.append(Flag.INSUFFICIENT_FIT_POINTS)
    return features, flags
