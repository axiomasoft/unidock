"""Gradual Offloading gate: Holm–Bonferroni across 5 classes, shadow -> canary -> promote."""

from __future__ import annotations

import hashlib
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from .cohort_guard import (
    ALLOWED_TRAINING_COHORTS as ALLOWED_TRAINING_COHORTS,
)
from .cohort_guard import (
    PROTECTED_COHORTS as PROTECTED_COHORTS,
)
from .cohort_guard import (
    guard_training_rows,
)
from .readiness import DEFAULT_M_MAX, compute_kish_deff

PROTECTED_ERROR_CLASSES: tuple[str, ...] = ("comma", "minus", "zero", "unit", "wrong_address")
DEFAULT_FWER_ALPHA = 0.05
DEFAULT_MIN_CLASS_N_EFF = 200.0


def validate_training_cohort(origins: Sequence[Mapping]) -> dict[str, int]:
    """Fail closed if any family overlaps regression, evaluation or unknown cohorts."""
    return guard_training_rows(
        origins,
        allowed_cohorts=ALLOWED_TRAINING_COHORTS,
        require_family_id=True,
        error_prefix="cohort_leak",
        conflict_prefix="family_cohort_conflict",
    )


@dataclass(frozen=True)
class OffloadMetrics:
    total_targets: int
    correct_pairs: int
    wrong_address: int
    escalations: int

    def __post_init__(self):
        if self.total_targets <= 0:
            raise ValueError("total_targets must be positive")
        if self.correct_pairs < 0 or self.wrong_address < 0 or self.escalations < 0:
            raise ValueError("metrics must be non-negative")

    @property
    def pair_accuracy(self) -> float:
        return self.correct_pairs / self.total_targets

    @property
    def escalation_rate(self) -> float:
        return self.escalations / self.total_targets


def evaluate_offloading(
    baseline: OffloadMetrics,
    tuned: OffloadMetrics,
    *,
    min_accuracy_delta: float = 0.0,
    max_wrong_address: int = 0,
) -> dict:
    """Compare baseline vs tuned local neural stack under Gradual Offloading rules."""
    acc_delta = tuned.pair_accuracy - baseline.pair_accuracy
    offload_reduction_pp = (baseline.escalation_rate - tuned.escalation_rate) * 100.0
    admitted = tuned.wrong_address <= max_wrong_address and acc_delta >= min_accuracy_delta - 1e-12
    return dict(
        baseline_pair_accuracy=round(baseline.pair_accuracy, 4),
        tuned_pair_accuracy=round(tuned.pair_accuracy, 4),
        accuracy_delta=round(acc_delta, 4),
        baseline_escalation_rate=round(baseline.escalation_rate, 4),
        tuned_escalation_rate=round(tuned.escalation_rate, 4),
        offload_reduction_pp=round(offload_reduction_pp, 2),
        tuned_wrong_address=tuned.wrong_address,
        admitted=admitted,
    )


def _count_escalations(reports: Sequence) -> tuple[int, int]:
    """Count (total_targets, escalations) from CascadeReport or HybridExecutionReport."""
    total = 0
    escalated = 0
    for rep in reports:
        decisions = getattr(rep, "decisions", ())
        for dec in decisions:
            total += 1
            if getattr(dec, "action", None) in ("escalate_agent", "escalate_gpu"):
                escalated += 1
    return total, escalated


def measure_cascade_offloading(
    baseline_reports: Sequence,
    tuned_reports: Sequence,
    *,
    baseline_correct: int,
    tuned_correct: int,
    baseline_wrong_address: int = 0,
    tuned_wrong_address: int = 0,
    min_accuracy_delta: float = 0.0,
    max_wrong_address: int = 0,
) -> dict:
    """Measure Gradual Offloading reduction directly from cascade/hybrid execution reports."""
    base_total, base_esc = _count_escalations(baseline_reports)
    tuned_total, tuned_esc = _count_escalations(tuned_reports)
    if base_total == 0 or tuned_total == 0:
        raise ValueError("reports must contain at least one decision")
    baseline = OffloadMetrics(base_total, baseline_correct, baseline_wrong_address, base_esc)
    tuned = OffloadMetrics(tuned_total, tuned_correct, tuned_wrong_address, tuned_esc)
    return evaluate_offloading(
        baseline,
        tuned,
        min_accuracy_delta=min_accuracy_delta,
        max_wrong_address=max_wrong_address,
    )


@dataclass(frozen=True)
class ClassEvalSample:
    class_name: str
    baseline_errors: int
    tuned_errors: int
    n_raw: int
    family_counts: Mapping[str, int]
    b_only_errors: int | None = None
    t_only_errors: int | None = None


def _valid_sample(s: ClassEvalSample) -> bool:
    if type(s.n_raw) is not int or s.n_raw <= 0 or not isinstance(s.family_counts, Mapping):
        return False
    if not all(
        isinstance(key, str) and key.strip() and type(count) is int and count > 0
        for key, count in s.family_counts.items()
    ):
        return False
    if sum(s.family_counts.values()) != s.n_raw:
        return False
    if not all(type(count) is int and 0 <= count <= s.n_raw for count in (s.baseline_errors, s.tuned_errors)):
        return False
    base_only, tuned_only = s.b_only_errors, s.t_only_errors
    if base_only is None and tuned_only is None:
        return True
    if type(base_only) is not int or type(tuned_only) is not int or min(base_only, tuned_only) < 0:
        return False
    # The four paired outcomes (both, baseline only, tuned only, neither)
    # must be non-negative and produce the same two marginal counts.
    both = s.baseline_errors - base_only
    return both == s.tuned_errors - tuned_only and 0 <= both <= s.n_raw - base_only - tuned_only


def _valid_thresholds(fwer_alpha: float, min_n_eff: float) -> bool:
    return (
        type(fwer_alpha) in (int, float)
        and 0 < fwer_alpha <= DEFAULT_FWER_ALPHA
        and type(min_n_eff) in (int, float)
        and DEFAULT_MIN_CLASS_N_EFF <= min_n_eff < math.inf
    )


def _mcnemar_one_sided_regression_p(b_only_errors: int, t_only_errors: int) -> float:
    """Exact one-sided binomial test for H1: tuned errors > baseline errors (`t_only > b_only`)."""
    n = b_only_errors + t_only_errors
    if n == 0:
        return 1.0
    if t_only_errors <= 0:
        return 1.0
    # Sum C(n, k) * 0.5^n for k = t_only_errors .. n using log-gamma stability.
    log_half_n = n * math.log(0.5)
    p_val = 0.0
    for k in range(t_only_errors, n + 1):
        log_c = math.lgamma(n + 1) - math.lgamma(k + 1) - math.lgamma(n - k + 1)
        p_val += math.exp(log_c + log_half_n)
    return min(1.0, max(0.0, p_val))


def _two_prop_regression_p(s: ClassEvalSample, n_eff: float) -> float:
    """One-sided pooled z-test. Family clustering changes precision, not the observed error rates."""
    diff = s.tuned_errors - s.baseline_errors
    if diff <= 0:
        return 1.0
    # z / sqrt(2), simplified using the pooled proportion (b + t) / (2 * n_raw).
    # A positive difference guarantees a non-degenerate pooled variance.
    errors = s.tuned_errors + s.baseline_errors
    variance = errors * (2 * s.n_raw - errors)
    return math.erfc(diff * (Decimal(str(n_eff)) / variance).sqrt()) / 2


@dataclass(frozen=True)
class ClassGateResult:
    class_name: str
    n_eff: float
    baseline_errors: int
    tuned_errors: int
    raw_p_value: float
    adjusted_alpha: float
    regression_rejected: bool


@dataclass(frozen=True)
class HolmBonferroniReport:
    admitted: bool
    shadow_exit_allowed: bool
    fwer_alpha: float
    min_n_eff: float
    class_results: tuple[ClassGateResult, ...]
    blocking_reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "admitted": self.admitted,
            "shadow_exit_allowed": self.shadow_exit_allowed,
            "fwer_alpha": self.fwer_alpha,
            "min_n_eff": self.min_n_eff,
            "blocking_reasons": list(self.blocking_reasons),
            "class_results": [
                {
                    "class_name": c.class_name,
                    "n_eff": round(c.n_eff, 4),
                    "baseline_errors": c.baseline_errors,
                    "tuned_errors": c.tuned_errors,
                    "raw_p_value": round(c.raw_p_value, 6),
                    "adjusted_alpha": round(c.adjusted_alpha, 6),
                    "regression_rejected": c.regression_rejected,
                }
                for c in self.class_results
            ],
        }


def holm_bonferroni_gate(
    samples: Sequence[ClassEvalSample],
    *,
    fwer_alpha: float = DEFAULT_FWER_ALPHA,
    min_n_eff: float = DEFAULT_MIN_CLASS_N_EFF,
    max_wrong_address: int = 0,
    m_max_per_family: int = DEFAULT_M_MAX,
) -> HolmBonferroniReport:
    """Holm–Bonferroni step-down gate across all 5 protected classes (`FWER <= 0.05`)."""
    if not _valid_thresholds(fwer_alpha, min_n_eff):
        # Keep invalid non-finite user input out of serialized gate receipts.
        return HolmBonferroniReport(
            False, False, DEFAULT_FWER_ALPHA, DEFAULT_MIN_CLASS_N_EFF, (), ("invalid_thresholds",)
        )
    by_name = {s.class_name: s for s in samples}
    reasons: list[str] = []
    if type(m_max_per_family) is not int or not 1 <= m_max_per_family <= DEFAULT_M_MAX:
        reasons.append("invalid_family_cap")
    if type(max_wrong_address) is not int or max_wrong_address != 0:
        reasons.append("invalid_wrong_address_limit")
    if any(not _valid_sample(s) for s in samples):
        reasons.append("invalid_class_counts")
    missing = [c for c in PROTECTED_ERROR_CLASSES if c not in by_name]
    if missing:
        reasons.append(f"missing_protected_classes:{','.join(missing)}")
    if len(samples) != len(by_name):
        reasons.append("duplicate_offload_class")
    if reasons:
        return HolmBonferroniReport(False, False, fwer_alpha, min_n_eff, (), tuple(reasons))

    computed: list[tuple[ClassEvalSample, float, float]] = []
    shadow_exit = True
    for cls_name in PROTECTED_ERROR_CLASSES:
        s = by_name[cls_name]
        kish = compute_kish_deff(s.family_counts, m_max=m_max_per_family)
        n_eff = kish.n_eff
        if n_eff < min_n_eff:
            shadow_exit = False
            reasons.append(f"insufficient_n_eff:{cls_name}:{n_eff:.2f}<{min_n_eff:.2f}")
        if s.b_only_errors is not None and s.t_only_errors is not None:
            p_val = _mcnemar_one_sided_regression_p(s.b_only_errors, s.t_only_errors)
        else:
            p_val = _two_prop_regression_p(s, n_eff)
        if cls_name == "wrong_address" and s.tuned_errors > max_wrong_address:
            reasons.append(f"wrong_address_exceeded:{s.tuned_errors}>{max_wrong_address}")
        computed.append((s, n_eff, p_val))

    # Holm-Bonferroni step-down ordering (ascending raw p-value).
    m = len(computed)
    ordered = sorted(computed, key=lambda item: item[2])
    rejected_map: dict[str, tuple[bool, float]] = {}
    still_rejecting = True
    for rank, (s, _n_eff, p_val) in enumerate(ordered):
        adj_alpha = fwer_alpha / (m - rank)
        is_reg = False
        if still_rejecting and p_val <= adj_alpha:
            is_reg = True
            reasons.append(f"holm_regression:{s.class_name}:p={p_val:.4f}<={adj_alpha:.4f}")
        else:
            still_rejecting = False
        rejected_map[s.class_name] = (is_reg, adj_alpha)

    results = tuple(
        ClassGateResult(
            class_name=s.class_name,
            n_eff=n_eff,
            baseline_errors=s.baseline_errors,
            tuned_errors=s.tuned_errors,
            raw_p_value=p_val,
            adjusted_alpha=rejected_map[s.class_name][1],
            regression_rejected=rejected_map[s.class_name][0],
        )
        for s, n_eff, p_val in computed
    )
    admitted = shadow_exit and not reasons
    return HolmBonferroniReport(admitted, shadow_exit, fwer_alpha, min_n_eff, results, tuple(reasons))


def canary_bucket(family_id: str) -> int:
    """Deterministic `hash(family_id) mod 100` routing bucket for canary rollouts."""
    return int(hashlib.sha256(family_id.encode("utf-8")).hexdigest()[:8], 16) % 100


class OffloadRolloutManager:
    """State machine for `shadow -> canary_5 -> canary_20 -> promoted` with SHA-256 rollback."""

    def __init__(self, *, candidate_sha: str, stable_sha: str | None = None) -> None:
        self.candidate_sha = candidate_sha
        self.stable_sha = stable_sha if stable_sha and stable_sha != candidate_sha else None
        self.stage = "shadow"
        self.active_sha = self.stable_sha

    def canary_percent(self) -> int:
        return {"shadow": 0, "canary_5": 5, "canary_20": 20, "promoted": 100, "rolled_back": 0}[self.stage]

    def route_family(self, family_id: str) -> str | None:
        """Return pinned SHA-256 serving `family_id` (`5%` / `20%` canary by whole family)."""
        pct = self.canary_percent()
        if pct == 0:
            return self.stable_sha
        if pct == 100:
            return self.candidate_sha
        return self.candidate_sha if canary_bucket(family_id) < pct else self.stable_sha

    def advance(self, gate_report: HolmBonferroniReport) -> str:
        if (
            not _valid_thresholds(gate_report.fwer_alpha, gate_report.min_n_eff)
            or not gate_report.shadow_exit_allowed
            or not gate_report.admitted
            or gate_report.blocking_reasons
            or len(gate_report.class_results) != len(PROTECTED_ERROR_CLASSES)
            or {c.class_name for c in gate_report.class_results} != set(PROTECTED_ERROR_CLASSES)
            or any(
                c.regression_rejected
                or not gate_report.min_n_eff <= c.n_eff < math.inf
                or not 0 <= c.raw_p_value <= 1
                or (c.class_name == "wrong_address" and c.tuned_errors != 0)
                for c in gate_report.class_results
            )
        ):
            return self.stage
        transitions = {"shadow": "canary_5", "canary_5": "canary_20", "canary_20": "promoted"}
        if self.stage in transitions:
            self.stage = transitions[self.stage]
            self.active_sha = self.candidate_sha if self.stage == "promoted" else self.stable_sha
        return self.stage

    def verify_or_rollback(
        self,
        observed_sha: str,
        *,
        regression_detected: bool = False,
    ) -> dict[str, Any]:
        """Auto-rollback to pinned `stable_sha` on SHA mismatch or live regression."""
        if observed_sha != self.candidate_sha or regression_detected:
            self.stage = "rolled_back"
            self.active_sha = self.stable_sha
            reason = "sha_mismatch" if observed_sha != self.candidate_sha else "live_regression"
            return {"rolled_back": True, "stage": self.stage, "active_sha": self.active_sha, "reason": reason}
        return {"rolled_back": False, "stage": self.stage, "active_sha": self.active_sha, "reason": None}
