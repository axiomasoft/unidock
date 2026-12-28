"""Pure-stdlib calibration metrics weighted 1/F by family_id plus Pre-Calibration Power Check."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from adapters.ocr.cascade.risk_bounds import (
    clopper_pearson_ucb,
    hoeffding_bentkus_ucb,
    min_families_for_crc,
    min_families_for_ltt,
)

__all__ = [
    "adaptive_calibration_error",
    "augrc",
    "brier_decomposition",
    "cluster_family_weights",
    "hoeffding_bentkus_ucb",
    "mce_at_tail",
    "pre_calibration_power_check",
    "smooth_ece",
    "weighted_nll",
    "worst_stratum_coverage_at_alpha",
]


def _clamp01(x: float) -> float:
    if isinstance(x, bool) or not math.isfinite(x):
        return 0.0
    return max(0.0, min(1.0, float(x)))


def cluster_family_weights(family_ids: Sequence[str]) -> list[float]:
    """Return cluster weights `1 / (F * n_{f(i)})` so every family contributes equally."""
    if not family_ids:
        return []
    counts: dict[str, int] = defaultdict(int)
    for fid in family_ids:
        counts[str(fid)] += 1
    f_total = float(len(counts))
    return [1.0 / (f_total * float(counts[str(fid)])) for fid in family_ids]


def _resolve_weights(n: int, family_ids: Sequence[str] | None, weights: Sequence[float] | None) -> list[float]:
    if weights is not None:
        ws = [max(0.0, float(w)) for w in weights]
        s = sum(ws) or 1.0
        return [w / s for w in ws]
    if family_ids is not None:
        return cluster_family_weights(family_ids)
    return [1.0 / float(max(1, n))] * n


def smooth_ece(
    scores: Sequence[float],
    labels: Sequence[int],
    *,
    family_ids: Sequence[str] | None = None,
    weights: Sequence[float] | None = None,
    bandwidth: float = 0.05,
    grid_points: int = 101,
) -> float:
    """Kernel-smoothed Expected Calibration Error (`smECE`) weighted `1/F` by family."""
    n = len(scores)
    if n == 0 or len(labels) != n:
        return 0.0
    bw = max(1e-3, float(bandwidth))
    ws = _resolve_weights(n, family_ids, weights)
    xs = [_clamp01(s) for s in scores]
    ys = [1.0 if int(y) else 0.0 for y in labels]
    # Gaussian kernel smoothing over residual r_i = y_i - p_i (Błasiok & Nakkiran 2023).
    inv_2bw2 = 1.0 / (2.0 * bw * bw)
    denom_g = float(max(1, grid_points - 1))
    num_abs = 0.0
    norm_factor = 0.0
    for g in range(grid_points):
        t = g / denom_g
        ker_sum = 0.0
        res_sum = 0.0
        for x, y, w in zip(xs, ys, ws, strict=False):
            k = w * math.exp(-((t - x) ** 2) * inv_2bw2)
            ker_sum += k
            res_sum += k * (y - x)
        norm_factor += ker_sum
        if ker_sum > 0.0:
            num_abs += abs(res_sum)
    return round(num_abs / norm_factor, 6) if norm_factor > 0.0 else 0.0


def adaptive_calibration_error(
    scores: Sequence[float],
    labels: Sequence[int],
    *,
    family_ids: Sequence[str] | None = None,
    weights: Sequence[float] | None = None,
    n_bins: int = 10,
) -> float:
    """Adaptive (equal-mass) Calibration Error (`ACE`) weighted `1/F` by family."""
    n = len(scores)
    if n == 0 or len(labels) != n:
        return 0.0
    ws = _resolve_weights(n, family_ids, weights)
    ordered = sorted(
        zip((_clamp01(s) for s in scores), (1.0 if int(y) else 0.0 for y in labels), ws, strict=False),
        key=lambda t: t[0],
    )
    target_w = 1.0 / float(max(1, n_bins))
    ace = 0.0
    cur_w = cur_s = cur_y = 0.0
    for s, y, w in ordered:
        cur_w += w
        cur_s += w * s
        cur_y += w * y
        if cur_w >= target_w:
            ace += abs(cur_y - cur_s)
            cur_w = cur_s = cur_y = 0.0
    if cur_w > 0.0:
        ace += abs(cur_y - cur_s)
    return round(ace, 6)


def mce_at_tail(
    scores: Sequence[float],
    labels: Sequence[int],
    *,
    family_ids: Sequence[str] | None = None,
    weights: Sequence[float] | None = None,
    tail_threshold: float = 0.85,
    n_bins: int = 5,
) -> float:
    """Maximum Calibration Error (`MCE@tail`) restricted to high-confidence auto-accept tail."""
    n = len(scores)
    if n == 0 or len(labels) != n:
        return 0.0
    ws = _resolve_weights(n, family_ids, weights)
    tail = [
        (s, 1.0 if int(y) else 0.0, w)
        for s, y, w in zip((_clamp01(x) for x in scores), labels, ws, strict=False)
        if s >= tail_threshold
    ]
    if not tail:
        return 0.0
    span = max(1e-6, 1.0 - tail_threshold)
    bins: list[list[float]] = [[0.0, 0.0, 0.0] for _ in range(max(1, n_bins))]
    for s, y, w in tail:
        idx = min(n_bins - 1, int(((s - tail_threshold) / span) * n_bins))
        bins[idx][0] += w
        bins[idx][1] += w * s
        bins[idx][2] += w * y
    return round(max((abs(y_s / w_s - p_s / w_s) for w_s, p_s, y_s in bins if w_s > 0.0), default=0.0), 6)


def brier_decomposition(
    scores: Sequence[float],
    labels: Sequence[int],
    *,
    family_ids: Sequence[str] | None = None,
    weights: Sequence[float] | None = None,
    n_bins: int = 10,
) -> dict[str, float]:
    """Murphy decomposition `Brier = REL - RES + UNC` weighted `1/F` by family."""
    n = len(scores)
    if n == 0 or len(labels) != n:
        return {"brier": 0.0, "reliability": 0.0, "resolution": 0.0, "uncertainty": 0.0}
    ws = _resolve_weights(n, family_ids, weights)
    xs = [_clamp01(s) for s in scores]
    ys = [1.0 if int(y) else 0.0 for y in labels]
    y_bar = sum(w * y for w, y in zip(ws, ys, strict=False))
    unc = y_bar * (1.0 - y_bar)
    bins: list[list[float]] = [[0.0, 0.0, 0.0] for _ in range(max(1, n_bins))]
    for x, y, w in zip(xs, ys, ws, strict=False):
        idx = min(n_bins - 1, int(x * n_bins))
        bins[idx][0] += w
        bins[idx][1] += w * x
        bins[idx][2] += w * y
    rel = res = 0.0
    for bw, bs, by in bins:
        if bw <= 0.0:
            continue
        p_bin, y_bin = bs / bw, by / bw
        rel += bw * ((p_bin - y_bin) ** 2)
        res += bw * ((y_bin - y_bar) ** 2)
    brier_bin = rel - res + unc
    brier_raw = sum(w * ((x - y) ** 2) for x, y, w in zip(xs, ys, ws, strict=False))
    return {
        "brier": round(brier_raw, 6),
        "brier_binned": round(brier_bin, 6),
        "reliability": round(rel, 6),
        "resolution": round(res, 6),
        "uncertainty": round(unc, 6),
    }


def weighted_nll(
    scores: Sequence[float],
    labels: Sequence[int],
    *,
    family_ids: Sequence[str] | None = None,
    weights: Sequence[float] | None = None,
    eps: float = 1e-6,
) -> float:
    """Negative Log-Likelihood (`NLL`) weighted `1/F` by family."""
    n = len(scores)
    if n == 0 or len(labels) != n:
        return 0.0
    ws = _resolve_weights(n, family_ids, weights)
    total = 0.0
    for s, y, w in zip(scores, labels, ws, strict=False):
        p = max(eps, min(1.0 - eps, _clamp01(s)))
        total += -w * (math.log(p) if int(y) else math.log(1.0 - p))
    return round(total, 6)


def augrc(
    scores: Sequence[float],
    losses: Sequence[float | Decimal],
    *,
    family_ids: Sequence[str] | None = None,
) -> float:
    """Area Under Generalized Risk-Coverage curve (`AUGRC`) with strict `c > λ`."""
    n = len(scores)
    if n == 0 or len(losses) != n:
        return 0.0
    fids = list(family_ids) if family_ids is not None else [str(i) for i in range(n)]
    ws = cluster_family_weights(fids)
    thresholds = sorted({_clamp01(s) for s in scores} | {0.0, 1.0}, reverse=True)
    points: list[tuple[float, float]] = [(0.0, 0.0)]
    for lam in thresholds:
        cov = 0.0
        risk = 0.0
        for s, loss, w in zip(scores, losses, ws, strict=False):
            if _clamp01(s) > lam:
                cov += w
                risk += w * max(0.0, float(loss))
        points.append((cov, risk))
    area = 0.0
    for (c0, r0), (c1, r1) in zip(points, points[1:], strict=False):
        if c1 > c0:
            area += 0.5 * (r0 + r1) * (c1 - c0)
    return round(area, 6)


def worst_stratum_coverage_at_alpha(
    records: Sequence[Mapping[str, Any]],
    *,
    alpha: float = 0.02,
    delta: float = 0.05,
) -> dict[str, Any]:
    """Compute per-stratum certified coverage at risk `<= alpha` and worst-stratum coverage."""
    buckets: dict[str, dict[str, list[tuple[float, Decimal]]]] = defaultdict(lambda: defaultdict(list))
    for rec in records:
        st = str(rec.get("stratum", "default"))
        fam = str(rec["family_id"])
        buckets[st][fam].append((_clamp01(float(rec["score"])), Decimal(str(rec["loss"]))))
    if not buckets:
        return {"alpha": alpha, "worst_stratum": None, "worst_coverage": 0.0, "by_stratum": {}}
    s_count = len(buckets)
    delta_s = delta / float(s_count)
    by_stratum: dict[str, dict[str, Any]] = {}
    for st, fam_map in sorted(buckets.items()):
        all_scores = sorted({s for rows in fam_map.values() for s, _ in rows} | {0.0, 1.0}, reverse=True)
        best_cov = 0.0
        best_lam = 1.0
        for lam in all_scores:
            f_losses: list[Decimal] = []
            cov_sum = 0.0
            for rows in fam_map.values():
                acc = [loss for s, loss in rows if s > lam]
                f_losses.append(sum(acc, Decimal("0")) / Decimal(len(rows)))
                cov_sum += len(acc) / float(len(rows))
            if float(hoeffding_bentkus_ucb(f_losses, delta_s)) <= alpha:
                cov = cov_sum / float(len(fam_map))
                if cov > best_cov:
                    best_cov, best_lam = cov, lam
        by_stratum[st] = {
            "families": len(fam_map),
            "threshold_lambda": round(best_lam, 6),
            "coverage": round(best_cov, 6),
        }
    worst_st = min(by_stratum, key=lambda k: by_stratum[k]["coverage"])
    return {
        "alpha": alpha,
        "worst_stratum": worst_st,
        "worst_coverage": by_stratum[worst_st]["coverage"],
        "by_stratum": by_stratum,
    }


def pre_calibration_power_check(
    n_families: int,
    *,
    alpha: float = 0.02,
    delta: float = 0.05,
    strata_count: int = 1,
    bound: float = 1.0,
) -> dict[str, Any]:
    """Check whether `n_families` meets finite-sample CRC / Cluster-LTT certification thresholds."""
    if n_families < 0:
        raise ValueError("negative_family_count")
    crc_min_0 = min_families_for_crc(alpha, bound=bound, assumed_risk=0.0)
    crc_min_half = min_families_for_crc(alpha, bound=bound, assumed_risk=0.5 * alpha)
    ltt_min = min_families_for_ltt(alpha, delta=delta, strata_count=strata_count)
    ucb_zero = float(clopper_pearson_ucb(0, n_families, delta)) if n_families > 0 else 1.0
    crc_ready = n_families >= crc_min_0
    ltt_ready = n_families >= ltt_min
    return {
        "n_families": n_families,
        "alpha": alpha,
        "delta": delta,
        "strata_count": strata_count,
        "crc_f_min_zero_risk": crc_min_0,
        "crc_f_min_half_alpha": crc_min_half,
        "ltt_f_min": ltt_min,
        "cp_ucb_at_zero_errors": round(ucb_zero, 6),
        "crc_ready": crc_ready,
        "ltt_ready": ltt_ready,
        "recommended_lambda_if_zero_errors": "certifiable"
        if ltt_ready
        else ("transitional_crc" if crc_ready else "fail_closed_1.0"),
    }
