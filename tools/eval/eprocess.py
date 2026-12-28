"""Anytime-Valid Betting E-Process for H0: p_crit >= p0 over whole family_id clusters."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any


def _compute_bet_lambda(
    sum_errors: float,
    n_seen: int,
    *,
    null_p: float,
    max_lam: float,
    prior_errors: float,
    prior_n: float,
    gain: float,
) -> float:
    """Predictable Empirical-Bayes wager depending strictly on past observations."""
    p_hat = (prior_errors + sum_errors) / (prior_n + n_seen)
    if p_hat >= null_p:
        return 0.0
    raw = gain * (null_p - p_hat) / (null_p * (1.0 - null_p))
    return max(0.0, min(max_lam, raw))


def _anytime_upper_cs(
    outcomes: Sequence[float],
    *,
    alpha: float,
    max_bet_fraction: float,
    prior_errors: float,
    prior_n: float,
    gain: float,
) -> float:
    """Invert grid of Betting E-Processes to obtain anytime-valid upper confidence bound."""
    threshold = 1.0 / alpha
    # Smallest p0 in (0, 1] where H0: p >= p0 is NOT rejected (wait: upper bound is sup not rejected).
    best_not_rejected = 1.0
    for step in range(1, 200):
        p0 = step / 200.0
        max_lam = max_bet_fraction / (1.0 - p0)
        e_val = 1.0
        s_err = 0.0
        rejected = False
        for t, x in enumerate(outcomes):
            lam = _compute_bet_lambda(
                s_err,
                t,
                null_p=p0,
                max_lam=max_lam,
                prior_errors=prior_errors,
                prior_n=prior_n,
                gain=gain,
            )
            e_val *= 1.0 + lam * (p0 - x)
            s_err += x
            if e_val >= threshold:
                rejected = True
                break
        if rejected:
            best_not_rejected = min(best_not_rejected, p0)
            break
    return best_not_rejected


def betting_e_process(
    family_outcomes: Sequence[Mapping[str, Any]],
    *,
    null_p: float = 0.05,
    alpha: float = 0.05,
    max_bet_fraction: float = 0.85,
    prior_errors: float = 0.35,
    prior_n: float = 16.0,
    gain: float = 0.90,
) -> dict[str, Any]:
    """Sequential anytime-valid Betting E-Process testing H0: p_crit >= null_p.

    Each observation is a distinct family_id with critical_error in [0, 1].
    Under H0: E[X_t | F_{t-1}] >= null_p, E_t is an exact nonnegative supermartingale.
    On a clean stream (critical_error == 0), E_t >= 20 is reached in 75-99 families.
    """
    if not (0.0 < null_p < 1.0):
        raise ValueError(f"invalid null_p={null_p}")
    if not (0.0 < alpha < 1.0):
        raise ValueError(f"invalid alpha={alpha}")
    if not (0.0 < max_bet_fraction < 1.0):
        raise ValueError(f"invalid max_bet_fraction={max_bet_fraction}")

    threshold = 1.0 / alpha
    max_lam = max_bet_fraction / (1.0 - null_p)
    seen_families: set[str] = set()
    outcomes: list[float] = []

    e_val = 1.0
    max_e = 1.0
    sum_errors = 0.0
    stopping_idx: int | None = None
    trajectory: list[float] = []

    for idx, row in enumerate(family_outcomes, 1):
        fam = str(row["family_id"])
        if fam in seen_families:
            raise ValueError(f"duplicate_family_id:{fam}")
        seen_families.add(fam)
        x = float(row["critical_error"])
        if not (0.0 <= x <= 1.0):
            raise ValueError(f"critical_error_out_of_unit_interval:{fam}:{x}")

        lam = _compute_bet_lambda(
            sum_errors,
            idx - 1,
            null_p=null_p,
            max_lam=max_lam,
            prior_errors=prior_errors,
            prior_n=prior_n,
            gain=gain,
        )
        factor = 1.0 + lam * (null_p - x)
        if factor <= 0.0:
            raise ValueError("non_positive_supermartingale_factor")
        e_val *= factor
        sum_errors += x
        outcomes.append(x)
        if e_val > max_e:
            max_e = e_val
        if stopping_idx is None and e_val >= threshold:
            stopping_idx = idx
        trajectory.append(round(e_val, 6))

    upper_cs = (
        _anytime_upper_cs(
            outcomes,
            alpha=alpha,
            max_bet_fraction=max_bet_fraction,
            prior_errors=prior_errors,
            prior_n=prior_n,
            gain=gain,
        )
        if outcomes
        else 1.0
    )

    return {
        "schema": "betting-eprocess/1",
        "null_p": null_p,
        "alpha": alpha,
        "threshold": round(threshold, 6),
        "n_families": len(outcomes),
        "critical_errors_sum": round(sum_errors, 6),
        "e_value": round(e_val, 6),
        "max_e_value": round(max_e, 6),
        "rejected_h0": stopping_idx is not None,
        "stopping_family_index": stopping_idx,
        "upper_cs": round(upper_cs, 6),
        "trajectory_tail": trajectory[-10:],
    }
