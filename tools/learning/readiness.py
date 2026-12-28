"""Readiness Gate (Kish DEFF), family-strict 80/20 split, replay buffer, L2-SP, and Canary."""

from __future__ import annotations

import hashlib
import random
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from tools.learning.cohort_guard import (
    ALLOWED_TRAINING_COHORTS,
    guard_training_rows,
)
from tools.learning.cohort_guard import (
    extract_family_id as _family_id,
)

ALLOWED_COHORTS = ALLOWED_TRAINING_COHORTS
DEFAULT_SEED = 20261224
DEFAULT_M_MAX = 20
DEFAULT_MIN_N_EFF = 30.0
DEFAULT_CANARY_LINES = 200
DEFAULT_CANARY_MAX_DEG_PP = 0.2

TIER_MINIMUMS: dict[str, dict[str, int]] = {
    "critic_v2": {"min_real": 150, "min_families": 15, "min_synthetic": 5000, "min_n_eff": 30},
    "tsr_edges": {"min_real": 50, "min_families": 10, "min_synthetic": 1000, "min_n_eff": 10},
    "calibration": {"min_real": 150, "min_families": 15, "min_synthetic": 0, "min_n_eff": 15},
    "l1_lora": {"min_real": 300, "min_families": 25, "min_synthetic": 0, "min_n_eff": 30},
    "vlm_lora": {"min_real": 1000, "min_families": 50, "min_synthetic": 0, "min_n_eff": 30},
}


def resolve_tier_minimums(tier: str) -> dict[str, int]:
    """Resolve readiness minimums from static tiers or registered `TrainerRegistry` plugins."""
    if tier in TIER_MINIMUMS:
        return TIER_MINIMUMS[tier]
    from tools.learning.trainers.registry import default_trainer_registry

    dyn = default_trainer_registry().readiness_tiers()
    if tier in dyn:
        return dyn[tier]
    raise ValueError(f"unsupported_tier:{tier}")


@dataclass(frozen=True)
class KishStats:
    n_raw: int
    n_capped: int
    num_families: int
    kish_deff: float
    n_eff: float
    m_max: int


def compute_kish_deff(family_counts: Mapping[str, int], *, m_max: int = DEFAULT_M_MAX) -> KishStats:
    """Compute Kish design effect (`DEFF`) and effective sample size `n_eff` after capping."""
    if m_max <= 0:
        raise ValueError("m_max_must_be_positive")
    n_raw = 0
    capped: list[int] = []
    for _fam, count in sorted(family_counts.items()):
        c = int(count)
        if c < 0:
            raise ValueError("negative_family_count")
        if c == 0:
            continue
        n_raw += c
        capped.append(min(c, m_max))
    if not capped:
        return KishStats(n_raw=0, n_capped=0, num_families=0, kish_deff=1.0, n_eff=0.0, m_max=m_max)
    n_capped = sum(capped)
    sum_sq = sum(m * m for m in capped)
    n_eff = (n_capped * n_capped) / sum_sq
    deff = (n_capped * sum_sq) / (n_capped * n_capped)
    return KishStats(
        n_raw=n_raw,
        n_capped=n_capped,
        num_families=len(capped),
        kish_deff=round(deff, 6),
        n_eff=round(n_eff, 6),
        m_max=m_max,
    )


def _check_cohorts(rows: Sequence[Mapping[str, Any]]) -> None:
    guard_training_rows(
        rows,
        allowed_cohorts=ALLOWED_COHORTS,
        require_family_id=True,
        error_prefix="cohort_leak",
        conflict_prefix="family_cohort_conflict",
    )


@dataclass(frozen=True)
class ReadinessResult:
    ready: bool
    tier: str
    reasons: tuple[str, ...]
    n_raw: int
    n_capped: int
    num_families: int
    synthetic_count: int
    kish_deff: float
    n_eff: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "ready": self.ready,
            "tier": self.tier,
            "reasons": list(self.reasons),
            "n_raw": self.n_raw,
            "n_capped": self.n_capped,
            "num_families": self.num_families,
            "synthetic_count": self.synthetic_count,
            "kish_deff": self.kish_deff,
            "n_eff": self.n_eff,
        }


def evaluate_readiness(
    tier: str,
    real_rows: Sequence[Mapping[str, Any]],
    synthetic_count: int = 0,
    *,
    m_max: int = DEFAULT_M_MAX,
    min_n_eff: float | None = None,
) -> ReadinessResult:
    """Enforce Readiness Gate minimums and Kish `n_eff >= 30` before launching training."""
    spec = resolve_tier_minimums(tier)
    if synthetic_count < 0:
        raise ValueError("negative_synthetic_count")
    _check_cohorts(real_rows)
    eff_floor = float(spec["min_n_eff"] if min_n_eff is None else min_n_eff)
    counts = Counter(_family_id(r) for r in real_rows)
    kish = compute_kish_deff(counts, m_max=m_max)
    reasons: list[str] = []
    if kish.n_capped < spec["min_real"]:
        reasons.append(f"insufficient_real_rows:{kish.n_capped}<{spec['min_real']}")
    if kish.num_families < spec["min_families"]:
        reasons.append(f"insufficient_families:{kish.num_families}<{spec['min_families']}")
    if synthetic_count < spec["min_synthetic"]:
        reasons.append(f"insufficient_synthetic_rows:{synthetic_count}<{spec['min_synthetic']}")
    if kish.n_eff < eff_floor:
        reasons.append(f"insufficient_n_eff:{kish.n_eff:.2f}<{eff_floor:.2f}")
    return ReadinessResult(
        ready=not reasons,
        tier=tier,
        reasons=tuple(reasons),
        n_raw=kish.n_raw,
        n_capped=kish.n_capped,
        num_families=kish.num_families,
        synthetic_count=synthetic_count,
        kish_deff=kish.kish_deff,
        n_eff=kish.n_eff,
    )


def split_by_family_id(
    rows: Sequence[Mapping[str, Any]],
    *,
    train_ratio: float = 0.8,
    seed: int = DEFAULT_SEED,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Deterministic 80/20 split strictly by `family_id` with D15 cohort enforcement."""
    if not (0.0 < train_ratio < 1.0):
        raise ValueError("invalid_train_ratio")
    _check_cohorts(rows)
    train_rows: list[dict[str, Any]] = []
    val_rows: list[dict[str, Any]] = []
    threshold = int(round(train_ratio * 10_000))
    for row in rows:
        fam = _family_id(row)
        bucket = int(hashlib.sha256(f"{seed}:{fam}".encode()).hexdigest()[:8], 16) % 10_000
        if bucket < threshold:
            train_rows.append(dict(row))
        else:
            val_rows.append(dict(row))
    train_fams = {_family_id(r) for r in train_rows}
    val_fams = {_family_id(r) for r in val_rows}
    if train_fams & val_fams:
        raise ValueError("family_split_overlap")
    return train_rows, val_rows


def build_replay_buffer(
    synthetic_rows: Sequence[Mapping[str, Any]],
    real_rows: Sequence[Mapping[str, Any]],
    *,
    synthetic_ratio: float = 0.75,
    m_max: int = DEFAULT_M_MAX,
    seed: int = DEFAULT_SEED,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Build anti-forgetting replay buffer: 70–80% synthetic / 20–30% eligible real, capped at `m_max`."""
    if not (0.70 <= synthetic_ratio <= 0.80):
        raise ValueError("synthetic_ratio_must_be_in_0.70_0.80")
    if m_max <= 0:
        raise ValueError("m_max_must_be_positive")
    _check_cohorts(synthetic_rows)
    _check_cohorts(real_rows)
    rng = random.Random(seed)  # noqa: S311  # deterministic replay sampling seed, non-crypto

    # Cap real rows strictly at m_max per family_id.
    by_family: dict[str, list[dict[str, Any]]] = {}
    for row in real_rows:
        fam = _family_id(row)
        by_family.setdefault(fam, []).append(dict(row))
    capped_real: list[dict[str, Any]] = []
    for fam in sorted(by_family):
        group = by_family[fam]
        rng.shuffle(group)
        capped_real.extend(group[:m_max])
    if not capped_real or not synthetic_rows:
        raise ValueError("replay_buffer_requires_both_synthetic_and_real")

    target_syn = int(round(len(capped_real) * (synthetic_ratio / (1.0 - synthetic_ratio))))
    syn_pool = [dict(r) for r in synthetic_rows]
    rng.shuffle(syn_pool)
    if target_syn <= len(syn_pool):
        chosen_syn = syn_pool[:target_syn]
    else:
        chosen_syn = [syn_pool[i % len(syn_pool)] for i in range(target_syn)]
    combined = [*chosen_syn, *capped_real]
    rng.shuffle(combined)
    actual_syn_ratio = len(chosen_syn) / len(combined)
    stats = {
        "total": len(combined),
        "synthetic_count": len(chosen_syn),
        "real_count": len(capped_real),
        "synthetic_ratio": round(actual_syn_ratio, 4),
        "m_max": m_max,
        "num_real_families": len(by_family),
    }
    return combined, stats


def l2_sp_penalty(
    weights: Sequence[float],
    v0_weights: Sequence[float],
    *,
    alpha: float = 1e-3,
) -> float:
    """L2-SP regularization penalty `0.5 * alpha * ||w - w_0||_2^2` against frozen base `v0`."""
    if len(weights) != len(v0_weights):
        raise ValueError("l2_sp_shape_mismatch")
    return 0.5 * alpha * sum((w - w0) * (w - w0) for w, w0 in zip(weights, v0_weights, strict=False))


def l2_sp_gradient(
    weights: Sequence[float],
    v0_weights: Sequence[float],
    *,
    alpha: float = 1e-3,
) -> list[float]:
    """Gradient of L2-SP penalty with respect to `weights`."""
    if len(weights) != len(v0_weights):
        raise ValueError("l2_sp_shape_mismatch")
    return [alpha * (w - w0) for w, w0 in zip(weights, v0_weights, strict=False)]


@dataclass(frozen=True)
class CanaryResult:
    passed: bool
    baseline_cer: float
    tuned_cer: float
    cer_delta_pp: float
    canary_lines: int
    max_degradation_pp: float
    reason: str | None = None


def evaluate_canary_non_forgetting(
    baseline_cer: float,
    tuned_cer: float,
    *,
    canary_lines: int = DEFAULT_CANARY_LINES,
    min_canary_lines: int = DEFAULT_CANARY_LINES,
    max_degradation_pp: float = DEFAULT_CANARY_MAX_DEG_PP,
) -> CanaryResult:
    """Stop promotion if canary (< 200 lines) is incomplete or CER regresses > 0.2 pp."""
    delta_pp = round((float(tuned_cer) - float(baseline_cer)) * 100.0, 6)
    if canary_lines < min_canary_lines:
        return CanaryResult(
            passed=False,
            baseline_cer=baseline_cer,
            tuned_cer=tuned_cer,
            cer_delta_pp=delta_pp,
            canary_lines=canary_lines,
            max_degradation_pp=max_degradation_pp,
            reason=f"insufficient_canary_lines:{canary_lines}<{min_canary_lines}",
        )
    if delta_pp > max_degradation_pp + 1e-12:
        return CanaryResult(
            passed=False,
            baseline_cer=baseline_cer,
            tuned_cer=tuned_cer,
            cer_delta_pp=delta_pp,
            canary_lines=canary_lines,
            max_degradation_pp=max_degradation_pp,
            reason=f"canary_regression:{delta_pp:.4f}pp>{max_degradation_pp:.4f}pp",
        )
    return CanaryResult(
        passed=True,
        baseline_cer=baseline_cer,
        tuned_cer=tuned_cer,
        cer_delta_pp=delta_pp,
        canary_lines=canary_lines,
        max_degradation_pp=max_degradation_pp,
        reason=None,
    )
