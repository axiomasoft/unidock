"""Cluster-Robust StratPPI++, Predict-Then-Debias Bootstrap, Active Inference, and Neyman allocation."""

from __future__ import annotations

import math
import random
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any

NEYMAN_60_STRATA: dict[str, int] = {
    "xlsx": 6,
    "legacy": 6,
    "text_pdf": 8,
    "scan": 14,
    "mixed": 11,
    "word": 6,
    "xml": 4,
    "container": 5,
}

NEYMAN_120_STRATA: dict[str, int] = {
    "xlsx": 8,
    "legacy": 8,
    "text_pdf": 16,
    "scan": 32,
    "mixed": 32,
    "word": 8,
    "xml": 8,
    "container": 8,
}

_Z_95 = 1.959963984540054


def _normal_z(alpha_sig: float) -> float:
    if abs(alpha_sig - 0.05) < 1e-9:
        return _Z_95
    # Rational Acklam-style approximation for general two-sided normal quantile.
    p = 1.0 - alpha_sig * 0.5
    t = math.sqrt(-2.0 * math.log(1.0 - p))
    c0, c1, c2 = 2.515517, 0.802853, 0.010328
    d1, d2, d3 = 1.432788, 0.189269, 0.001308
    return t - (c0 + c1 * t + c2 * t * t) / (1.0 + d1 * t + d2 * t * t + d3 * t * t * t)


def _mean(xs: Sequence[float]) -> float:
    return sum(xs) / len(xs) if xs else 0.0


def _sample_var(xs: Sequence[float]) -> float:
    if len(xs) < 2:
        return 0.0
    m = _mean(xs)
    return sum((x - m) ** 2 for x in xs) / (len(xs) - 1)


def _sample_cov(xs: Sequence[float], ys: Sequence[float]) -> float:
    if len(xs) < 2:
        return 0.0
    mx, my = _mean(xs), _mean(ys)
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True)) / (len(xs) - 1)


def _group_by_stratum_family(
    records: Sequence[Mapping[str, Any]],
    *,
    require_y: bool,
) -> dict[str, dict[str, list[dict[str, float]]]]:
    out: dict[str, dict[str, list[dict[str, float]]]] = defaultdict(lambda: defaultdict(list))
    fam_stratum: dict[str, str] = {}
    for rec in records:
        stratum = str(rec.get("stratum", "default"))
        fam = str(rec["family_id"])
        prev = fam_stratum.get(fam)
        if prev is not None and prev != stratum:
            raise ValueError(f"family_in_multiple_strata:{fam}:{prev}!={stratum}")
        fam_stratum[fam] = stratum
        entry = {"f": float(rec["f"])}
        if require_y:
            entry["y"] = float(rec["y"])
        out[stratum][fam].append(entry)
    return out


def neyman_allocation(
    strata_stds: Mapping[str, float],
    total_budget: int,
    *,
    min_per_stratum: int = 4,
) -> dict[str, int]:
    """Compute optimal Neyman sample allocation proportional to stratum std dev."""
    if not strata_stds:
        raise ValueError("strata_stds must not be empty")
    k = len(strata_stds)
    if total_budget < k * min_per_stratum:
        raise ValueError("total_budget smaller than minimum allocation across strata")
    remaining = total_budget - k * min_per_stratum
    weights = {s: max(0.0, float(v)) for s, v in strata_stds.items()}
    w_sum = sum(weights.values())
    alloc = {s: min_per_stratum for s in strata_stds}
    if w_sum == 0.0:
        for i, s in enumerate(sorted(alloc)):
            if i < remaining:
                alloc[s] += 1
        return alloc

    raw = {s: remaining * weights[s] / w_sum for s in strata_stds}
    floors = {s: int(math.floor(v)) for s, v in raw.items()}
    for s, inc in floors.items():
        alloc[s] += inc
    leftover = remaining - sum(floors.values())
    by_frac = sorted(strata_stds.keys(), key=lambda s: (-(raw[s] - floors[s]), s))
    for i in range(leftover):
        alloc[by_frac[i]] += 1
    return alloc


def evaluate_pilot_icc_rho(pilot_records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Assess intra-family ICC and proxy-to-gold correlation rho on pilot blind families."""
    if not pilot_records:
        raise ValueError("pilot_records must not be empty")
    by_fam: dict[str, list[tuple[float, float]]] = defaultdict(list)
    ys: list[float] = []
    fs: list[float] = []
    for rec in pilot_records:
        y = float(rec["y"])
        f = float(rec["f"])
        by_fam[str(rec["family_id"])].append((y, f))
        ys.append(y)
        fs.append(f)

    # Pearson correlation rho between gold y and model proxy f.
    vy, vf = _sample_var(ys), _sample_var(fs)
    cov = _sample_cov(ys, fs)
    rho = cov / math.sqrt(vy * vf) if (vy > 0.0 and vf > 0.0) else 0.0

    # One-way ANOVA ICC(1) across families.
    k = len(by_fam)
    n_tot = len(ys)
    if k < 2 or n_tot <= k:
        icc = 0.0
    else:
        grand = _mean(ys)
        ss_between = sum(len(vs) * (_mean([p[0] for p in vs]) - grand) ** 2 for vs in by_fam.values())
        ss_within = sum(sum((p[0] - _mean([q[0] for q in vs])) ** 2 for p in vs) for vs in by_fam.values())
        msb = ss_between / (k - 1)
        msw = ss_within / (n_tot - k)
        n0 = (n_tot - sum(len(vs) ** 2 for vs in by_fam.values()) / n_tot) / (k - 1)
        denom = msb + (n0 - 1.0) * msw
        icc = max(0.0, min(1.0, (msb - msw) / denom)) if denom > 0.0 else 0.0

    expand = rho < 0.50
    return {
        "n_families": k,
        "n_records": n_tot,
        "rho": round(rho, 6),
        "icc": round(icc, 6),
        "expand_budget_to_100_120": expand,
        "recommended_blind_budget": 120 if expand else 60,
    }


def _cluster_means_by_stratum(
    grouped: Mapping[str, Mapping[str, Sequence[Mapping[str, float]]]],
) -> dict[str, list[dict[str, float]]]:
    result: dict[str, list[dict[str, float]]] = {}
    for stratum, fams in sorted(grouped.items()):
        rows: list[dict[str, float]] = []
        for items in fams.values():
            f_bar = _mean([it["f"] for it in items])
            row: dict[str, float] = {"f": f_bar}
            if "y" in items[0]:
                row["y"] = _mean([it["y"] for it in items])
            rows.append(row)
        result[stratum] = rows
    return result


def _calc_strata_weights(
    lab_clusters: Mapping[str, Sequence[dict[str, float]]],
    unlab_clusters: Mapping[str, Sequence[dict[str, float]]],
    provided: Mapping[str, float] | None,
) -> dict[str, float]:
    strata = sorted(lab_clusters.keys())
    if provided is not None:
        total = sum(float(provided[s]) for s in strata)
        if total <= 0.0:
            raise ValueError("strata_weights must sum to a positive number")
        return {s: float(provided[s]) / total for s in strata}
    counts = {s: len(lab_clusters[s]) + len(unlab_clusters.get(s, ())) for s in strata}
    total = sum(counts.values())
    return {s: counts[s] / total for s in strata}


def _compute_strat_point(
    lab_c: Mapping[str, Sequence[dict[str, float]]],
    unlab_c: Mapping[str, Sequence[dict[str, float]]],
    weights: Mapping[str, float],
) -> tuple[float, dict[str, float], float, float]:
    """Return (ppi_point, lambdas, sandwich_var, classical_var)."""
    point = 0.0
    sandwich_var = 0.0
    classical_var = 0.0
    lambdas: dict[str, float] = {}
    for s, w in weights.items():
        l_rows = lab_c[s]
        u_rows = unlab_c.get(s, ())
        n_l = len(l_rows)
        n_u = len(u_rows)
        y_l = [r["y"] for r in l_rows]
        f_l = [r["f"] for r in l_rows]
        f_u = [r["f"] for r in u_rows]

        var_f_l = _sample_var(f_l)
        var_f_u = _sample_var(f_u) if n_u >= 2 else var_f_l
        cov_yf = _sample_cov(y_l, f_l)
        denom = var_f_l + (n_l / n_u) * var_f_u if n_u > 0 else 0.0
        lam = (cov_yf / denom) if denom > 1e-12 else 0.0
        lam = max(0.0, min(1.0, lam)) if n_u > 0 else 0.0
        lambdas[s] = round(lam, 6)

        mean_f_u = _mean(f_u) if n_u > 0 else 0.0
        mean_f_l = _mean(f_l)
        mean_y_l = _mean(y_l)
        est_s = (mean_y_l + lam * (mean_f_u - mean_f_l)) if n_u > 0 else mean_y_l
        point += w * est_s

        # Cluster-robust sandwich variance (whole family_id clusters are the sampling unit).
        rect = [y - lam * f for y, f in zip(y_l, f_l, strict=True)]
        var_s = _sample_var(rect) / max(1, n_l)
        if n_u > 0:
            var_s += (lam * lam) * _sample_var(f_u) / max(1, n_u)
        sandwich_var += (w * w) * var_s
        classical_var += (w * w) * (_sample_var(y_l) / max(1, n_l))
    return point, lambdas, sandwich_var, classical_var


def predict_then_debias_bootstrap(
    labeled: Sequence[Mapping[str, Any]],
    unlabeled: Sequence[Mapping[str, Any]],
    *,
    strata_weights: Mapping[str, float] | None = None,
    n_boot: int = 2000,
    seed: int = 20261224,
    alpha_sig: float = 0.05,
) -> dict[str, Any]:
    """Stratified cluster bootstrap Predict-Then-Debias for small strata (n_k < 15)."""
    lab_c = _cluster_means_by_stratum(_group_by_stratum_family(labeled, require_y=True))
    unlab_c = _cluster_means_by_stratum(_group_by_stratum_family(unlabeled, require_y=False))
    weights = _calc_strata_weights(lab_c, unlab_c, strata_weights)
    point, lambdas, _, classical_var = _compute_strat_point(lab_c, unlab_c, weights)

    rng = random.Random(seed)  # noqa: S311  # deterministic bootstrap seed, non-crypto
    boot_vals: list[float] = []
    for _ in range(n_boot):
        b_lab = {s: [rows[rng.randrange(len(rows))] for _ in range(len(rows))] for s, rows in lab_c.items()}
        b_unlab = {
            s: ([rows[rng.randrange(len(rows))] for _ in range(len(rows))] if rows else [])
            for s, rows in unlab_c.items()
        }
        b_pt, _, _, _ = _compute_strat_point(b_lab, b_unlab, weights)
        boot_vals.append(b_pt)
    boot_vals.sort()
    lo_idx = max(0, int(math.floor((alpha_sig / 2.0) * n_boot)))
    hi_idx = min(n_boot - 1, int(math.ceil((1.0 - alpha_sig / 2.0) * n_boot)) - 1)
    boot_var = _sample_var(boot_vals)
    var_red = (1.0 - boot_var / classical_var) * 100.0 if classical_var > 0.0 else 0.0
    return {
        "method_used": "predict_then_debias_bootstrap",
        "point": round(point, 6),
        "ci_low": round(boot_vals[lo_idx], 6),
        "ci_high": round(boot_vals[hi_idx], 6),
        "se": round(math.sqrt(max(0.0, boot_var)), 6),
        "classical_se": round(math.sqrt(max(0.0, classical_var)), 6),
        "variance_reduction_pct": round(var_red, 2),
        "effective_label_savings_pct": round(max(0.0, var_red), 2),
        "lambdas": lambdas,
        "n_boot": n_boot,
        "min_stratum_families": min(len(rows) for rows in lab_c.values()),
    }


def cluster_robust_strat_ppi_pp(
    labeled: Sequence[Mapping[str, Any]],
    unlabeled: Sequence[Mapping[str, Any]],
    *,
    strata_weights: Mapping[str, float] | None = None,
    alpha_sig: float = 0.05,
    small_stratum_threshold: int = 15,
    n_boot: int = 2000,
    seed: int = 20261224,
    ignore_clusters: bool = False,
) -> dict[str, Any]:
    """Cluster-Robust StratPPI++ with automatic small-stratum bootstrap fallback."""
    if ignore_clusters:
        raise ValueError("naive_iid_ppi_forbidden:cluster_robust_by_family_id_required")
    if not labeled:
        raise ValueError("labeled must not be empty")
    if not (0.0 < alpha_sig < 1.0):
        raise ValueError(f"invalid alpha_sig={alpha_sig}")

    lab_c = _cluster_means_by_stratum(_group_by_stratum_family(labeled, require_y=True))
    unlab_c = _cluster_means_by_stratum(_group_by_stratum_family(unlabeled, require_y=False))
    min_nk = min(len(rows) for rows in lab_c.values())

    if min_nk < small_stratum_threshold:
        return predict_then_debias_bootstrap(
            labeled,
            unlabeled,
            strata_weights=strata_weights,
            n_boot=n_boot,
            seed=seed,
            alpha_sig=alpha_sig,
        )

    weights = _calc_strata_weights(lab_c, unlab_c, strata_weights)
    point, lambdas, sandwich_var, classical_var = _compute_strat_point(lab_c, unlab_c, weights)
    se = math.sqrt(max(0.0, sandwich_var))
    z = _normal_z(alpha_sig)
    var_red = (1.0 - sandwich_var / classical_var) * 100.0 if classical_var > 0.0 else 0.0
    return {
        "method_used": "cluster_robust_strat_ppi_pp",
        "point": round(point, 6),
        "ci_low": round(point - z * se, 6),
        "ci_high": round(point + z * se, 6),
        "se": round(se, 6),
        "classical_se": round(math.sqrt(max(0.0, classical_var)), 6),
        "variance_reduction_pct": round(var_red, 2),
        "effective_label_savings_pct": round(max(0.0, var_red), 2),
        "lambdas": lambdas,
        "min_stratum_families": min_nk,
        "n_labeled_families": sum(len(rows) for rows in lab_c.values()),
        "n_unlabeled_families": sum(len(rows) for rows in unlab_c.values()),
    }


def active_statistical_inference(
    records: Sequence[Mapping[str, Any]],
    *,
    tau: float = 0.20,
    alpha_sig: float = 0.05,
) -> dict[str, Any]:
    """Cluster-robust Active Statistical Inference with propensity clipping tau in [0.15, 0.25]."""
    if not (0.15 <= tau <= 0.25):
        raise ValueError(f"tau_out_of_range:{tau}:expected_[0.15,0.25]")
    if not records:
        raise ValueError("records must not be empty")

    fam_scores: dict[str, list[float]] = defaultdict(list)
    labeled_count = 0
    for rec in records:
        f_val = float(rec["f"])
        prob = max(tau, min(1.0, float(rec.get("propensity", tau))))
        selected = int(bool(rec.get("selected", False)))
        if selected:
            labeled_count += 1
            y_val = float(rec["y"])
            psi = f_val + (y_val - f_val) / prob
        else:
            psi = f_val
        fam_scores[str(rec["family_id"])].append(psi)

    cluster_vals = [_mean(vs) for vs in fam_scores.values()]
    point = _mean(cluster_vals)
    se = math.sqrt(_sample_var(cluster_vals) / max(1, len(cluster_vals)))
    z = _normal_z(alpha_sig)
    return {
        "schema": "active-statistical-inference/1",
        "tau": tau,
        "point": round(point, 6),
        "ci_low": round(point - z * se, 6),
        "ci_high": round(point + z * se, 6),
        "se": round(se, 6),
        "n_families": len(cluster_vals),
        "n_records": len(records),
        "labeled_fraction": round(labeled_count / len(records), 6),
    }
