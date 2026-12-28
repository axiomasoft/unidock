"""Two-level multiple-testing gatekeeping: Holm-Bonferroni / e-Holm (FWER) + BH (FDR)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def holm_bonferroni(
    p_values: Mapping[str, float],
    *,
    alpha: float = 0.05,
) -> dict[str, Any]:
    """Step-down Holm-Bonferroni procedure controlling FWER <= alpha."""
    if not (0.0 < alpha < 1.0):
        raise ValueError(f"invalid alpha={alpha}")
    if not p_values:
        return {
            "method": "holm_bonferroni",
            "alpha": alpha,
            "rejected": {},
            "adjusted_p": {},
            "any_rejected": False,
            "all_rejected": False,
        }

    ordered = sorted(p_values.items(), key=lambda kv: (float(kv[1]), kv[0]))
    m = len(ordered)
    rejected: dict[str, bool] = {}
    adjusted: dict[str, float] = {}
    stop = False
    running_max = 0.0
    for idx, (name, raw_p) in enumerate(ordered):
        p = float(raw_p)
        if not (0.0 <= p <= 1.0):
            raise ValueError(f"invalid_p_value:{name}:{p}")
        denom = m - idx
        adj = min(1.0, max(running_max, p * denom))
        running_max = adj
        adjusted[name] = round(adj, 6)
        if not stop and p <= alpha / denom:
            rejected[name] = True
        else:
            stop = True
            rejected[name] = False

    return {
        "method": "holm_bonferroni",
        "alpha": alpha,
        "rejected": rejected,
        "adjusted_p": adjusted,
        "any_rejected": any(rejected.values()),
        "all_rejected": all(rejected.values()),
    }


def e_holm(
    e_values: Mapping[str, float],
    *,
    alpha: float = 0.05,
) -> dict[str, Any]:
    """Step-down e-Holm procedure for e-values controlling FWER <= alpha."""
    if not (0.0 < alpha < 1.0):
        raise ValueError(f"invalid alpha={alpha}")
    if not e_values:
        return {
            "method": "e_holm",
            "alpha": alpha,
            "rejected": {},
            "thresholds": {},
            "any_rejected": False,
            "all_rejected": False,
        }

    # Largest e-values first; compare e_(k) >= (m - k + 1) / alpha.
    ordered = sorted(e_values.items(), key=lambda kv: (-float(kv[1]), kv[0]))
    m = len(ordered)
    rejected: dict[str, bool] = {}
    thresholds: dict[str, float] = {}
    stop = False
    for idx, (name, raw_e) in enumerate(ordered):
        e_val = float(raw_e)
        if e_val < 0.0:
            raise ValueError(f"invalid_e_value:{name}:{e_val}")
        thresh = (m - idx) / alpha
        thresholds[name] = round(thresh, 6)
        if not stop and e_val >= thresh:
            rejected[name] = True
        else:
            stop = True
            rejected[name] = False

    return {
        "method": "e_holm",
        "alpha": alpha,
        "rejected": rejected,
        "thresholds": thresholds,
        "any_rejected": any(rejected.values()),
        "all_rejected": all(rejected.values()),
    }


def benjamini_hochberg(
    p_values: Mapping[str, float],
    *,
    q: float = 0.05,
) -> dict[str, Any]:
    """Step-up Benjamini-Hochberg procedure controlling FDR <= q."""
    if not (0.0 < q < 1.0):
        raise ValueError(f"invalid q={q}")
    if not p_values:
        return {"method": "benjamini_hochberg", "q": q, "rejected": {}, "adjusted_q": {}, "any_rejected": False}

    ordered = sorted(p_values.items(), key=lambda kv: (float(kv[1]), kv[0]))
    m = len(ordered)
    max_pass_rank = 0
    for rank, (name, raw_p) in enumerate(ordered, 1):
        p = float(raw_p)
        if not (0.0 <= p <= 1.0):
            raise ValueError(f"invalid_p_value:{name}:{p}")
        if p <= (rank / m) * q:
            max_pass_rank = rank

    # Compute BH adjusted q-values monotonically from largest rank down.
    adjusted: dict[str, float] = {}
    running_min = 1.0
    for rank in range(m, 0, -1):
        name, raw_p = ordered[rank - 1]
        adj = min(running_min, (float(raw_p) * m) / rank)
        running_min = adj
        adjusted[name] = round(adj, 6)

    rejected = {name: (rank <= max_pass_rank) for rank, (name, _) in enumerate(ordered, 1)}
    return {
        "method": "benjamini_hochberg",
        "q": q,
        "rejected": rejected,
        "adjusted_q": adjusted,
        "any_rejected": any(rejected.values()),
    }


def two_level_gatekeeping(
    *,
    primary_p: Mapping[str, float] | None = None,
    primary_e: Mapping[str, float] | None = None,
    secondary_p: Mapping[str, float] | None = None,
    alpha: float = 0.05,
    q: float = 0.05,
    gate_mode: str = "all",
) -> dict[str, Any]:
    """Two-level gatekeeping: primary FWER (Holm/e-Holm) unlocks secondary BH (FDR)."""
    if (primary_p is None) == (primary_e is None):
        raise ValueError("provide exactly one of primary_p or primary_e")
    if gate_mode not in ("all", "any"):
        raise ValueError(f"unsupported gate_mode:{gate_mode}")

    primary_res = (
        holm_bonferroni(primary_p, alpha=alpha) if primary_p is not None else e_holm(primary_e or {}, alpha=alpha)
    )
    unlocked = bool(primary_res["all_rejected"] if gate_mode == "all" else primary_res["any_rejected"])
    if unlocked and secondary_p:
        secondary_res = benjamini_hochberg(secondary_p, q=q)
    elif secondary_p:
        secondary_res = {
            "method": "benjamini_hochberg",
            "q": q,
            "locked": True,
            "rejected": {k: False for k in secondary_p},
            "adjusted_q": {k: 1.0 for k in secondary_p},
            "any_rejected": False,
        }
    else:
        secondary_res = {
            "method": "benjamini_hochberg",
            "q": q,
            "locked": not unlocked,
            "rejected": {},
            "adjusted_q": {},
            "any_rejected": False,
        }
    return {
        "schema": "two-level-gatekeeping/1",
        "gate_mode": gate_mode,
        "secondary_unlocked": unlocked,
        "primary": primary_res,
        "secondary": secondary_res,
    }
