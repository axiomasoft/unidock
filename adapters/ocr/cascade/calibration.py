"""Cohort isolation, calibration certificates, and public facade for Cluster-LTT / CRC."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from adapters.ocr.cascade.calibration_fit import (
    ClusterConformalRiskControl,
    ClusterLTT,
    ConformalCalibrator,
    MondrianCalibrator,
    _clamp01_float,
    _family_losses_at,
    _group_by_family,
)
from adapters.ocr.cascade.risk_bounds import (
    LOSS_MATRIX_DECIMAL,
    _ceil6,
    _dec,
    _floor6,
    cell_loss_decimal,
    clopper_pearson_ucb,
    hb_p_value,
    hoeffding_bentkus_ucb,
    incomplete_beta,
    min_families_for_crc,
    min_families_for_ltt,
    wsr_ucb,
)

ALLOWED_CALIBRATION_COHORTS = frozenset({"development", "eligible_amendment", "synthetic"})
FORBIDDEN_CALIBRATION_COHORTS = frozenset({"evaluation", "holdout", "regression", "unknown"})
KRIPPEN_MIN = Decimal("0.800")
_ZERO_SHA = "0" * 64


@dataclass(frozen=True)
class CalibrationObservation:
    family_id: str
    score: float
    loss: Decimal
    modality: str = "pdf_scan"
    criticality: str = "critical_numeric"
    cohort: str = "development"

    def __post_init__(self) -> None:
        if not self.family_id:
            raise ValueError("empty_family_id")
        if not isinstance(self.loss, Decimal):
            object.__setattr__(self, "loss", _dec(self.loss))
        object.__setattr__(self, "score", _clamp01_float(self.score))


def assert_calibration_cohort_isolated(
    observations: Sequence[CalibrationObservation],
    *,
    evaluation_family_ids: Iterable[str] = (),
    krippendorff_alpha: Decimal | float | None = None,
) -> tuple[bool, tuple[str, ...]]:
    """Verify development/eligible_amendment cohort isolation and Krippendorff α >= 0.800."""
    reasons: list[str] = []
    eval_fams = {str(f) for f in evaluation_family_ids}
    seen_cohorts = {obs.cohort for obs in observations}
    bad = sorted(c for c in seen_cohorts if c in FORBIDDEN_CALIBRATION_COHORTS or c not in ALLOWED_CALIBRATION_COHORTS)
    if bad:
        reasons.append(f"forbidden_cohort:{','.join(bad)}")
    overlap = sorted({obs.family_id for obs in observations} & eval_fams)
    if overlap:
        reasons.append(f"evaluation_family_overlap:{len(overlap)}")
    if krippendorff_alpha is not None and _dec(krippendorff_alpha) < KRIPPEN_MIN:
        reasons.append("krippendorff_below_0_800")
    return (not reasons, tuple(reasons))


@dataclass(frozen=True)
class CalibrationCertificate:
    """Certified stratum threshold implementing `schemas/ocr/v1/calibration-certificate.json`."""

    modality: str
    criticality: str
    pol_version: str
    gate_epoch: int
    verifier_sha: str
    model_sha: str
    calibrator_kind: str
    method: str
    alpha: Decimal
    delta: Decimal
    bound: Decimal
    threshold_lambda: Decimal
    threshold_review: Decimal
    narrowing_lambda: Decimal | None
    marginal_risk_ucb: Decimal
    selected_risk_ucb: Decimal
    empirical_marginal_risk: Decimal
    empirical_selected_risk: Decimal
    coverage: Decimal
    min_coverage: Decimal
    family_count: int
    min_family_count: int
    strata_count: int
    krippendorff_alpha: Decimal | None
    cohort_isolated: bool
    status: str
    drift_stage: str
    fail_closed_reasons: tuple[str, ...] = field(default_factory=tuple)

    @property
    def effective_lambda(self) -> Decimal:
        if self.status in ("fail_closed", "revoked") or self.drift_stage == "red":
            return Decimal("1.000000")
        if self.narrowing_lambda is not None:
            return max(self.threshold_lambda, self.narrowing_lambda)
        return self.threshold_lambda

    def should_accept(self, score: float) -> bool:
        """Strict acceptance rule `c > effective_lambda` (never `>=`)."""
        eff = float(self.effective_lambda)
        return eff < 1.0 and _clamp01_float(score) > eff

    def invalidate_for_verifier(self, active_verifier_sha: str) -> CalibrationCertificate:
        if self.verifier_sha == active_verifier_sha:
            return self
        return CalibrationCertificate(
            **{
                **self.__dict__,
                "threshold_lambda": Decimal("1.000000"),
                "threshold_review": Decimal("1.000000"),
                "narrowing_lambda": Decimal("1.000000"),
                "status": "revoked",
                "drift_stage": "red",
                "fail_closed_reasons": self.fail_closed_reasons + ("verifier_changed",),
            }
        )

    def apply_drift_action(self, stage: str, narrowing_lambda: Decimal | float | None = None) -> CalibrationCertificate:
        if stage == "red":
            return CalibrationCertificate(
                **{
                    **self.__dict__,
                    "threshold_lambda": Decimal("1.000000"),
                    "threshold_review": Decimal("1.000000"),
                    "narrowing_lambda": Decimal("1.000000"),
                    "status": "fail_closed",
                    "drift_stage": "red",
                    "fail_closed_reasons": self.fail_closed_reasons + ("ecusum_red_drift",),
                }
            )
        if stage == "amber":
            if self.status in ("fail_closed", "revoked") or self.drift_stage == "red":
                return self
            n_lam = (
                self.threshold_lambda
                if narrowing_lambda is None
                else max(self.threshold_lambda, _ceil6(_dec(narrowing_lambda)))
            )
            return CalibrationCertificate(
                **{
                    **self.__dict__,
                    "narrowing_lambda": min(Decimal("1.000000"), n_lam),
                    "status": "amber",
                    "drift_stage": "amber",
                }
            )
        return self

    def to_dict(self) -> dict[str, Any]:
        return {
            "v": 1,
            "schema": "calibration-certificate/1",
            "acceptance_rule": "strict_gt",
            "stratum": {"modality": self.modality, "criticality": self.criticality},
            "pol_version": self.pol_version,
            "gate_epoch": self.gate_epoch,
            "verifier_sha": self.verifier_sha,
            "model_sha": self.model_sha,
            "calibrator_kind": self.calibrator_kind,
            "method": self.method,
            "alpha": str(self.alpha),
            "delta": str(self.delta),
            "bound": str(self.bound),
            "threshold_lambda": str(self.threshold_lambda),
            "threshold_review": str(self.threshold_review),
            "narrowing_lambda": str(self.narrowing_lambda) if self.narrowing_lambda is not None else None,
            "marginal_risk_ucb": str(self.marginal_risk_ucb),
            "selected_risk_ucb": str(self.selected_risk_ucb),
            "empirical_marginal_risk": str(self.empirical_marginal_risk),
            "empirical_selected_risk": str(self.empirical_selected_risk),
            "coverage": str(self.coverage),
            "min_coverage": str(self.min_coverage),
            "family_count": self.family_count,
            "min_family_count": self.min_family_count,
            "strata_count": self.strata_count,
            "krippendorff_alpha": str(self.krippendorff_alpha) if self.krippendorff_alpha is not None else None,
            "cohort_isolated": self.cohort_isolated,
            "status": self.status,
            "drift_stage": self.drift_stage,
            "fail_closed_reasons": list(self.fail_closed_reasons),
            "loss_matrix_decimal": {k: str(v) for k, v in LOSS_MATRIX_DECIMAL.items()},
        }


def _fail_closed_cert(
    *,
    modality: str,
    criticality: str,
    alpha: Decimal,
    delta: Decimal,
    bound: Decimal,
    family_count: int,
    min_family_count: int,
    strata_count: int,
    min_coverage: Decimal,
    reasons: Sequence[str],
    pol_version: str = _ZERO_SHA,
    gate_epoch: int = 1,
    verifier_sha: str = _ZERO_SHA,
    model_sha: str = _ZERO_SHA,
    calibrator_kind: str = "none",
    krippendorff_alpha: Decimal | None = None,
    cohort_isolated: bool = False,
) -> CalibrationCertificate:
    return CalibrationCertificate(
        modality=modality,
        criticality=criticality,
        pol_version=pol_version,
        gate_epoch=gate_epoch,
        verifier_sha=verifier_sha,
        model_sha=model_sha,
        calibrator_kind=calibrator_kind,
        method="fail_closed",
        alpha=_ceil6(alpha),
        delta=_ceil6(delta),
        bound=_ceil6(bound),
        threshold_lambda=Decimal("1.000000"),
        threshold_review=Decimal("1.000000"),
        narrowing_lambda=None,
        marginal_risk_ucb=_ceil6(bound),
        selected_risk_ucb=_ceil6(bound),
        empirical_marginal_risk=Decimal("0.000000"),
        empirical_selected_risk=Decimal("0.000000"),
        coverage=Decimal("0.000000"),
        min_coverage=_ceil6(min_coverage),
        family_count=family_count,
        min_family_count=min_family_count,
        strata_count=strata_count,
        krippendorff_alpha=_floor6(krippendorff_alpha) if krippendorff_alpha is not None else None,
        cohort_isolated=cohort_isolated,
        status="fail_closed",
        drift_stage="green",
        fail_closed_reasons=tuple(reasons),
    )


__all__ = [
    "ALLOWED_CALIBRATION_COHORTS",
    "CalibrationCertificate",
    "CalibrationObservation",
    "ClusterConformalRiskControl",
    "ClusterLTT",
    "ConformalCalibrator",
    "FORBIDDEN_CALIBRATION_COHORTS",
    "KRIPPEN_MIN",
    "LOSS_MATRIX_DECIMAL",
    "MondrianCalibrator",
    "_family_losses_at",
    "_group_by_family",
    "assert_calibration_cohort_isolated",
    "cell_loss_decimal",
    "clopper_pearson_ucb",
    "hb_p_value",
    "hoeffding_bentkus_ucb",
    "incomplete_beta",
    "min_families_for_crc",
    "min_families_for_ltt",
    "wsr_ucb",
]
