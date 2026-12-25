"""Pure-stdlib statistical rigor gates for D15 acceptance.

Implements:
  - Krippendorff's alpha (nominal, ordinal, interval) with bootstrap 95% CI (gate: ci_low >= 0.800)
  - Stratified cluster bootstrap by family_id (default 10 000 iterations per schemas/eval/v1/protocol.json)
  - Exact Clopper-Pearson intervals via regularized incomplete beta (Lentz continued fraction + bisection)
  - Deterministic Needleman-Wunsch aligned F1
"""

from __future__ import annotations

import argparse
from collections import defaultdict
import json
import math
from pathlib import Path
import random
import sys
from typing import Any, Callable, Sequence

from tools.eval.calibration_metrics import (
    adaptive_calibration_error,
    augrc,
    brier_decomposition,
    hoeffding_bentkus_ucb,
    mce_at_tail,
    pre_calibration_power_check,
    smooth_ece,
    weighted_nll,
    worst_stratum_coverage_at_alpha,
)
from tools.eval.eprocess import betting_e_process
from tools.eval.gatekeeping import (
    benjamini_hochberg,
    e_holm,
    holm_bonferroni,
    two_level_gatekeeping,
)
from tools.eval.iaa import (
    cluster_krippendorff_alpha_ci,
    eval_alpha_decimal,
    eval_alpha_role,
    eval_alpha_struct,
    eval_gamma_2d_iou,
    evaluate_four_channel_iaa,
)
from tools.eval.ppi import (
    NEYMAN_60_STRATA,
    NEYMAN_120_STRATA,
    active_statistical_inference,
    cluster_robust_strat_ppi_pp,
    evaluate_pilot_icc_rho,
    neyman_allocation,
    predict_then_debias_bootstrap,
)
from tools.eval.stats_math import (
    _beta_ppf,
    _betacf,
    clopper_pearson_ci,
    needleman_wunsch_aligned_f1,
    regularized_incomplete_beta,
)

__all__ = [
    "NEYMAN_60_STRATA",
    "NEYMAN_120_STRATA",
    "_beta_ppf",
    "_betacf",
    "active_statistical_inference",
    "adaptive_calibration_error",
    "augrc",
    "benjamini_hochberg",
    "betting_e_process",
    "brier_decomposition",
    "clopper_pearson_ci",
    "cluster_bootstrap_by_family",
    "cluster_krippendorff_alpha_ci",
    "cluster_robust_strat_ppi_pp",
    "e_holm",
    "eval_alpha_decimal",
    "eval_alpha_role",
    "eval_alpha_struct",
    "eval_gamma_2d_iou",
    "evaluate_four_channel_iaa",
    "evaluate_pilot_icc_rho",
    "hoeffding_bentkus_ucb",
    "holm_bonferroni",
    "krippendorff_alpha",
    "krippendorff_alpha_ci",
    "main",
    "mce_at_tail",
    "needleman_wunsch_aligned_f1",
    "neyman_allocation",
    "pre_calibration_power_check",
    "predict_then_debias_bootstrap",
    "regularized_incomplete_beta",
    "run_d15_gate_suite",
    "smooth_ece",
    "two_level_gatekeeping",
    "weighted_nll",
    "worst_stratum_coverage_at_alpha",
]

ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# Krippendorff's alpha
# ---------------------------------------------------------------------------


def _metric_delta_sq(level: str, a: Any, b: Any, rank_map: dict[Any, float] | None = None) -> float:
    if level == "nominal":
        return 0.0 if a == b else 1.0
    if level == "interval":
        diff = float(a) - float(b)
        return diff * diff
    if level == "ordinal":
        assert rank_map is not None
        diff = rank_map[a] - rank_map[b]
        return diff * diff
    raise ValueError(f"unsupported measurement level: {level}")


def krippendorff_alpha(
    reliability_matrix: Sequence[Sequence[Any]],
    level: str = "nominal",
) -> float:
    """Compute Krippendorff's alpha for coders x units matrix (None = missing)."""
    if len(reliability_matrix) < 2:
        raise ValueError("insufficient_pairable_units")
    n_units = len(reliability_matrix[0])
    if n_units == 0:
        raise ValueError("insufficient_pairable_units")
    for row in reliability_matrix:
        if len(row) != n_units:
            raise ValueError("all coder rows must have the same number of units")

    # Collect per-unit non-missing ratings
    units: list[list[Any]] = []
    all_values: list[Any] = []
    for u in range(n_units):
        vals = [row[u] for row in reliability_matrix if row[u] is not None]
        if len(vals) >= 2:
            units.append(vals)
            all_values.extend(vals)

    total_n = len(all_values)
    if total_n < 2:
        raise ValueError("insufficient_pairable_units")

    rank_map: dict[Any, float] | None = None
    if level == "ordinal":
        counts: dict[Any, int] = defaultdict(int)
        for v in all_values:
            counts[v] += 1
        ordered = sorted(counts.keys())
        cum = 0.0
        rank_map = {}
        for k in ordered:
            c = counts[k]
            rank_map[k] = cum + c / 2.0
            cum += c

    # Observed disagreement Do
    do_num = 0.0
    for vals in units:
        m = len(vals)
        unit_sum = 0.0
        for i in range(m):
            for j in range(i + 1, m):
                unit_sum += _metric_delta_sq(level, vals[i], vals[j], rank_map)
        do_num += (2.0 * unit_sum) / (m - 1)
    d_o = do_num / total_n

    # Expected disagreement De
    freq: dict[Any, int] = defaultdict(int)
    for v in all_values:
        freq[v] += 1
    unique_vals = list(freq.keys())
    de_num = 0.0
    for i in range(len(unique_vals)):
        for j in range(i + 1, len(unique_vals)):
            vi, vj = unique_vals[i], unique_vals[j]
            de_num += 2.0 * freq[vi] * freq[vj] * _metric_delta_sq(level, vi, vj, rank_map)
    d_e = de_num / (total_n * (total_n - 1))

    if d_e == 0.0:
        return 1.0 if d_o == 0.0 else 0.0
    return 1.0 - (d_o / d_e)


def krippendorff_alpha_ci(
    reliability_matrix: Sequence[Sequence[Any]],
    level: str = "nominal",
    n_boot: int = 2000,
    seed: int = 20261224,
    alpha_sig: float = 0.05,
) -> dict[str, Any]:
    """Bootstrap 95% CI over units for Krippendorff's alpha."""
    if n_boot <= 0:
        raise ValueError("n_boot must be positive")
    if not (0.0 < alpha_sig < 1.0):
        raise ValueError(f"invalid alpha_sig={alpha_sig}")
    point = krippendorff_alpha(reliability_matrix, level=level)
    n_units = len(reliability_matrix[0])
    n_coders = len(reliability_matrix)
    rng = random.Random(seed)
    samples: list[float] = []
    skipped = 0
    for _ in range(n_boot):
        idxs = [rng.randrange(n_units) for _ in range(n_units)]
        resampled = [[reliability_matrix[c][i] for i in idxs] for c in range(n_coders)]
        try:
            samples.append(krippendorff_alpha(resampled, level=level))
        except ValueError:
            skipped += 1
    if not samples:
        raise ValueError("insufficient_pairable_units")
    samples.sort()
    eff_boot = len(samples)
    lo_idx = max(0, int(math.floor((alpha_sig / 2.0) * eff_boot)))
    hi_idx = min(eff_boot - 1, int(math.ceil((1.0 - alpha_sig / 2.0) * eff_boot)) - 1)
    ci_low = samples[lo_idx]
    ci_high = samples[hi_idx]
    return {
        "alpha": round(point, 6),
        "ci_low": round(ci_low, 6),
        "ci_high": round(ci_high, 6),
        "level": level,
        "n_units": n_units,
        "n_boot": n_boot,
        "n_boot_skipped": skipped,
        "gate_threshold": 0.800,
        "passes_gate": ci_low >= 0.800 and skipped == 0,
    }


# ---------------------------------------------------------------------------
# Stratified cluster bootstrap by family_id
# ---------------------------------------------------------------------------


def cluster_bootstrap_by_family(
    records: Sequence[dict[str, Any]],
    metric_fn: Callable[[Sequence[dict[str, Any]]], float],
    n_boot: int = 10000,
    seed: int = 20261224,
    alpha_sig: float = 0.05,
) -> dict[str, Any]:
    """Resample whole family_id clusters within strata."""
    if not records:
        raise ValueError("records must not be empty")
    if n_boot <= 0:
        raise ValueError("n_boot must be positive")
    if not (0.0 < alpha_sig < 1.0):
        raise ValueError(f"invalid alpha_sig={alpha_sig}")
    strata_families: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    family_stratum: dict[str, str] = {}
    for rec in records:
        stratum = str(rec.get("stratum", "default"))
        fam = str(rec["family_id"])
        prev = family_stratum.get(fam)
        if prev is not None and prev != stratum:
            raise ValueError(f"family_in_multiple_strata:{fam}:{prev}!={stratum}")
        family_stratum[fam] = stratum
        strata_families[stratum][fam].append(rec)
    all_families = set(family_stratum)

    strata_lists = {s: list(fams.values()) for s, fams in sorted(strata_families.items())}
    point = float(metric_fn(records))
    rng = random.Random(seed)
    samples: list[float] = []
    for _ in range(n_boot):
        drawn: list[dict[str, Any]] = []
        for fams in strata_lists.values():
            k = len(fams)
            for _ in range(k):
                drawn.extend(fams[rng.randrange(k)])
        samples.append(float(metric_fn(drawn)))
    samples.sort()
    lo_idx = max(0, int(math.floor((alpha_sig / 2.0) * n_boot)))
    hi_idx = min(n_boot - 1, int(math.ceil((1.0 - alpha_sig / 2.0) * n_boot)) - 1)
    ci_low = samples[lo_idx]
    ci_high = samples[hi_idx]
    return {
        "estimate": round(point, 6),
        "ci_low": round(ci_low, 6),
        "ci_high": round(ci_high, 6),
        "n_records": len(records),
        "n_families": len(all_families),
        "n_strata": len(strata_lists),
        "n_boot": n_boot,
        "seed": seed,
        "passes_zero_exclusion": (ci_low > 0.0) or (ci_high < 0.0),
    }


def run_d15_gate_suite(report_path: Path | None = None) -> dict[str, Any]:
    protocol = json.loads((ROOT / "schemas/eval/v1/protocol.json").read_text(encoding="utf-8"))
    strata: dict[str, int] = protocol["strata"]
    seed = int(protocol["seed"])

    # Synthetic 60-family series matching exact protocol strata (NOT real D15 acceptance).
    records: list[dict[str, Any]] = []
    fam_idx = 0
    for stratum, count in sorted(strata.items()):
        for k in range(count):
            fam_idx += 1
            base_ok = 1.0 if (k % 10 != 0 or stratum == "xlsx") else 0.0
            cand_ok = 1.0 if (k % 14 != 0 or stratum != "mixed") else 0.0
            records.append({
                "family_id": f"fam_{fam_idx:03d}",
                "stratum": stratum,
                "diff": cand_ok - base_ok,
                "cand_ok": cand_ok,
                "base_ok": base_ok,
            })

    # Synthetic double-annotation matrix for Krippendorff's alpha verification (60 items, 2 coders).
    coder_a = [f"label_{i % 6}" for i in range(60)]
    coder_b = list(coder_a)
    coder_b[7] = "label_5"
    coder_b[29] = "label_0"
    alpha_res = krippendorff_alpha_ci([coder_a, coder_b], level="nominal", n_boot=2000, seed=seed)

    boot_res = cluster_bootstrap_by_family(
        records,
        lambda rs: sum(float(r["diff"]) for r in rs) / len(rs),
        n_boot=int(protocol["bootstrap"]),
        seed=seed,
        alpha_sig=float(protocol["alpha"]),
    )
    cp_zero = clopper_pearson_ci(0, 60, alpha=0.05)
    nw_res = needleman_wunsch_aligned_f1(
        ["r1", "r2", "r3", "r4", "r5"],
        ["r1", "r2", "r3", "r4", "r5"],
    )

    report = {
        "schema": "d15-stats-gate/1",
        "protocol_version": protocol["version"],
        "synthetic_gate_verification": True,
        "real_d15_accepted": False,
        "regression_inventory_entries": 71,
        "planned_holdout_families": sum(strata.values()),
        "strata": strata,
        "krippendorff_alpha": alpha_res,
        "cluster_bootstrap": boot_res,
        "clopper_pearson_0_of_60": cp_zero,
        "calibration_power_check_60": pre_calibration_power_check(60, alpha=0.02, delta=0.05, strata_count=1),
        "needleman_wunsch_sample": {k: v for k, v in nw_res.items() if k != "aligned_pairs"},
        "gates_ok": (
            alpha_res["passes_gate"]
            and boot_res["n_families"] == 60
            and abs(cp_zero["upper_one_sided"] - (1.0 - 0.05 ** (1.0 / 60.0))) < 1e-4
            and nw_res["f1"] == 1.0
        ),
    }
    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run D15 statistical rigor gates.")
    parser.add_argument("--report", default="target/reports/d15-stats.json")
    args = parser.parse_args(argv)
    report = run_d15_gate_suite(ROOT / args.report)
    print(json.dumps({
        "schema": report["schema"],
        "gates_ok": report["gates_ok"],
        "real_d15_accepted": report["real_d15_accepted"],
        "alpha": report["krippendorff_alpha"]["alpha"],
        "alpha_ci_low": report["krippendorff_alpha"]["ci_low"],
        "cp_upper_one_sided_0_60": report["clopper_pearson_0_of_60"]["upper_one_sided"],
        "n_families": report["cluster_bootstrap"]["n_families"],
    }))
    return 0 if report["gates_ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
