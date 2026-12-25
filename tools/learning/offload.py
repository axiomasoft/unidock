"""Gradual Offloading evaluation protocol and cohort-leakage guard (18.6)."""
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

ALLOWED_TRAINING_COHORTS = frozenset({"synthetic", "development"})
PROTECTED_COHORTS = frozenset({"regression", "evaluation", "unknown"})


def validate_training_cohort(origins: Sequence[Mapping]) -> dict[str, int]:
    """Fail closed if any family overlaps regression, evaluation or unknown cohorts."""
    family_cohort: dict[str, str] = {}
    counts: dict[str, int] = {}
    for row in origins:
        cohort = str(row.get("cohort", "unknown"))
        family = str(row.get("family", "")).strip()
        if not family:
            raise ValueError("missing_family_id")
        if cohort in PROTECTED_COHORTS or cohort not in ALLOWED_TRAINING_COHORTS:
            raise ValueError(f"cohort_leak:{family}:{cohort}")
        prev = family_cohort.get(family)
        if prev is not None and prev != cohort:
            raise ValueError(f"family_cohort_conflict:{family}:{prev}!={cohort}")
        family_cohort[family] = cohort
        counts[cohort] = counts.get(cohort, 0) + 1
    return counts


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
    admitted = (
        tuned.wrong_address <= max_wrong_address
        and acc_delta >= min_accuracy_delta - 1e-12
    )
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
