"""Mondrian Cluster-LTT, Cluster-CRC, cohort isolation, and calibration certificates."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
import math
from typing import Any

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


def _clamp01_float(value: float) -> float:
    if isinstance(value, bool) or not math.isfinite(value):
        return 0.0
    return max(0.0, min(1.0, float(value)))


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

    def invalidate_for_verifier(self, active_verifier_sha: str) -> "CalibrationCertificate":
        if self.verifier_sha == active_verifier_sha:
            return self
        return CalibrationCertificate(
            **{**self.__dict__, "threshold_lambda": Decimal("1.000000"), "threshold_review": Decimal("1.000000"),
               "narrowing_lambda": Decimal("1.000000"), "status": "revoked", "drift_stage": "red",
               "fail_closed_reasons": self.fail_closed_reasons + ("verifier_changed",)}
        )

    def apply_drift_action(self, stage: str, narrowing_lambda: Decimal | float | None = None) -> "CalibrationCertificate":
        if stage == "red":
            return CalibrationCertificate(
                **{**self.__dict__, "threshold_lambda": Decimal("1.000000"), "threshold_review": Decimal("1.000000"),
                   "narrowing_lambda": Decimal("1.000000"), "status": "fail_closed", "drift_stage": "red",
                   "fail_closed_reasons": self.fail_closed_reasons + ("ecusum_red_drift",)}
            )
        if stage == "amber":
            if self.status in ("fail_closed", "revoked") or self.drift_stage == "red":
                return self
            n_lam = self.threshold_lambda if narrowing_lambda is None else max(self.threshold_lambda, _ceil6(_dec(narrowing_lambda)))
            return CalibrationCertificate(
                **{**self.__dict__, "narrowing_lambda": min(Decimal("1.000000"), n_lam),
                   "status": "amber", "drift_stage": "amber"}
            )
        return self

    def to_dict(self) -> dict[str, Any]:
        return {
            "v": 1, "schema": "calibration-certificate/1", "acceptance_rule": "strict_gt",
            "stratum": {"modality": self.modality, "criticality": self.criticality},
            "pol_version": self.pol_version, "gate_epoch": self.gate_epoch,
            "verifier_sha": self.verifier_sha, "model_sha": self.model_sha,
            "calibrator_kind": self.calibrator_kind, "method": self.method,
            "alpha": str(self.alpha), "delta": str(self.delta), "bound": str(self.bound),
            "threshold_lambda": str(self.threshold_lambda), "threshold_review": str(self.threshold_review),
            "narrowing_lambda": str(self.narrowing_lambda) if self.narrowing_lambda is not None else None,
            "marginal_risk_ucb": str(self.marginal_risk_ucb), "selected_risk_ucb": str(self.selected_risk_ucb),
            "empirical_marginal_risk": str(self.empirical_marginal_risk), "empirical_selected_risk": str(self.empirical_selected_risk),
            "coverage": str(self.coverage), "min_coverage": str(self.min_coverage),
            "family_count": self.family_count, "min_family_count": self.min_family_count,
            "strata_count": self.strata_count,
            "krippendorff_alpha": str(self.krippendorff_alpha) if self.krippendorff_alpha is not None else None,
            "cohort_isolated": self.cohort_isolated, "status": self.status, "drift_stage": self.drift_stage,
            "fail_closed_reasons": list(self.fail_closed_reasons),
            "loss_matrix_decimal": {k: str(v) for k, v in LOSS_MATRIX_DECIMAL.items()},
        }


def _fail_closed_cert(
    *, modality: str, criticality: str, alpha: Decimal, delta: Decimal, bound: Decimal,
    family_count: int, min_family_count: int, strata_count: int, min_coverage: Decimal,
    reasons: Sequence[str], pol_version: str = _ZERO_SHA, gate_epoch: int = 1,
    verifier_sha: str = _ZERO_SHA, model_sha: str = _ZERO_SHA, calibrator_kind: str = "none",
    krippendorff_alpha: Decimal | None = None, cohort_isolated: bool = False,
) -> CalibrationCertificate:
    return CalibrationCertificate(
        modality=modality, criticality=criticality, pol_version=pol_version, gate_epoch=gate_epoch,
        verifier_sha=verifier_sha, model_sha=model_sha, calibrator_kind=calibrator_kind, method="fail_closed",
        alpha=_ceil6(alpha), delta=_ceil6(delta), bound=_ceil6(bound),
        threshold_lambda=Decimal("1.000000"), threshold_review=Decimal("1.000000"), narrowing_lambda=None,
        marginal_risk_ucb=_ceil6(bound), selected_risk_ucb=_ceil6(bound),
        empirical_marginal_risk=Decimal("0.000000"), empirical_selected_risk=Decimal("0.000000"),
        coverage=Decimal("0.000000"), min_coverage=_ceil6(min_coverage),
        family_count=family_count, min_family_count=min_family_count, strata_count=strata_count,
        krippendorff_alpha=_floor6(krippendorff_alpha) if krippendorff_alpha is not None else None,
        cohort_isolated=cohort_isolated, status="fail_closed", drift_stage="green", fail_closed_reasons=tuple(reasons),
    )


def _group_by_family(observations: Sequence[CalibrationObservation]) -> dict[str, list[CalibrationObservation]]:
    grouped: dict[str, list[CalibrationObservation]] = defaultdict(list)
    for obs in observations:
        grouped[obs.family_id].append(obs)
    return grouped


def _family_losses_at(
    grouped: Mapping[str, list[CalibrationObservation]], lam: float, bound: Decimal
) -> tuple[list[Decimal], list[Decimal], Decimal]:
    marg: list[Decimal] = []
    sel: list[Decimal] = []
    cov_sum = Decimal("0")
    for obs_list in grouped.values():
        m_count = len(obs_list)
        acc = [max(Decimal("0"), min(bound, o.loss)) for o in obs_list if o.score > lam]
        marg.append(sum(acc, Decimal("0")) / Decimal(m_count))
        if acc:
            sel.append(sum(acc, Decimal("0")) / Decimal(len(acc)))
            cov_sum += Decimal(len(acc)) / Decimal(m_count)
    cov = cov_sum / Decimal(len(grouped)) if grouped else Decimal("0")
    return marg, sel, cov


class ClusterConformalRiskControl:
    """Cluster-level CRC over whole `family_id` with strict `c > λ` and exact Decimal risk."""

    @classmethod
    def fit(
        cls, observations: Sequence[CalibrationObservation], *,
        alpha: Decimal | float = Decimal("0.02"), bound: Decimal | float = Decimal("1.0"),
        min_coverage: Decimal | float = Decimal("0.0"), modality: str = "pdf_scan",
        criticality: str = "critical_numeric", evaluation_family_ids: Iterable[str] = (),
        krippendorff_alpha: Decimal | float | None = None, pol_version: str = _ZERO_SHA,
        gate_epoch: int = 1, verifier_sha: str = _ZERO_SHA, model_sha: str = _ZERO_SHA,
        calibrator_kind: str = "beta",
    ) -> CalibrationCertificate:
        a, b, min_cov = _dec(alpha), _dec(bound), _dec(min_coverage)
        f_min = min_families_for_crc(a, bound=b)
        grouped = _group_by_family(observations)
        n_fam = len(grouped)
        iso_ok, iso_reasons = assert_calibration_cohort_isolated(
            observations, evaluation_family_ids=evaluation_family_ids, krippendorff_alpha=krippendorff_alpha
        )
        reasons = list(iso_reasons)
        if n_fam < f_min:
            reasons.append(f"insufficient_families:{n_fam}<{f_min}")
        if reasons:
            return _fail_closed_cert(
                modality=modality, criticality=criticality, alpha=a, delta=Decimal("0.05"), bound=b,
                family_count=n_fam, min_family_count=f_min, strata_count=1, min_coverage=min_cov,
                reasons=reasons, pol_version=pol_version, gate_epoch=gate_epoch, verifier_sha=verifier_sha,
                model_sha=model_sha, calibrator_kind=calibrator_kind,
                krippendorff_alpha=_dec(krippendorff_alpha) if krippendorff_alpha is not None else None, cohort_isolated=iso_ok,
            )
        for lam in sorted({o.score for o in observations} | {0.0, 1.0}):
            marg, sel, cov = _family_losses_at(grouped, lam, b)
            sum_m = sum(marg, Decimal("0"))
            # Exact Decimal CRC inequality: (sum L_f(lam) + B) <= alpha * (F + 1).
            if (sum_m + b) <= a * Decimal(n_fam + 1) and cov >= min_cov:
                emp_m = sum_m / Decimal(n_fam)
                emp_s = (sum(sel, Decimal("0")) / Decimal(len(sel))) if sel else Decimal("0")
                return CalibrationCertificate(
                    modality=modality, criticality=criticality, pol_version=pol_version, gate_epoch=gate_epoch,
                    verifier_sha=verifier_sha, model_sha=model_sha, calibrator_kind=calibrator_kind, method="cluster_crc",
                    alpha=_ceil6(a), delta=Decimal("0.050000"), bound=_ceil6(b),
                    threshold_lambda=_ceil6(Decimal(str(lam))), threshold_review=_ceil6(Decimal(str(lam))),
                    narrowing_lambda=None, marginal_risk_ucb=_ceil6((sum_m + b) / Decimal(n_fam + 1)),
                    selected_risk_ucb=_ceil6(emp_s), empirical_marginal_risk=_ceil6(emp_m),
                    empirical_selected_risk=_ceil6(emp_s), coverage=_floor6(cov), min_coverage=_ceil6(min_cov),
                    family_count=n_fam, min_family_count=f_min, strata_count=1,
                    krippendorff_alpha=_floor6(_dec(krippendorff_alpha)) if krippendorff_alpha is not None else None,
                    cohort_isolated=True, status="active", drift_stage="green",
                )
        return _fail_closed_cert(
            modality=modality, criticality=criticality, alpha=a, delta=Decimal("0.05"), bound=b,
            family_count=n_fam, min_family_count=f_min, strata_count=1, min_coverage=min_cov,
            reasons=("no_feasible_crc_threshold",), pol_version=pol_version, gate_epoch=gate_epoch,
            verifier_sha=verifier_sha, model_sha=model_sha, calibrator_kind=calibrator_kind,
            krippendorff_alpha=_dec(krippendorff_alpha) if krippendorff_alpha is not None else None, cohort_isolated=True,
        )


class ClusterLTT:
    """Mondrian Cluster-LTT (HB/CP/WSR + FST + second barrier on selective risk R^sel)."""

    @classmethod
    def fit(
        cls, observations: Sequence[CalibrationObservation], *,
        alpha: Decimal | float = Decimal("0.02"), delta: Decimal | float = Decimal("0.05"),
        bound: Decimal | float = Decimal("1.0"), strata_count: int = 1,
        min_coverage: Decimal | float = Decimal("0.25"), method: str = "cluster_ltt_hb",
        modality: str = "pdf_scan", criticality: str = "critical_numeric",
        evaluation_family_ids: Iterable[str] = (), krippendorff_alpha: Decimal | float | None = None,
        pol_version: str = _ZERO_SHA, gate_epoch: int = 1, verifier_sha: str = _ZERO_SHA,
        model_sha: str = _ZERO_SHA, calibrator_kind: str = "beta",
    ) -> CalibrationCertificate:
        a, d, b, min_cov = _dec(alpha), _dec(delta), _dec(bound), _dec(min_coverage)
        delta_s = float(d) / float(max(1, strata_count))
        f_min = min_families_for_ltt(a, delta=d, strata_count=strata_count)
        grouped = _group_by_family(observations)
        n_fam = len(grouped)
        iso_ok, iso_reasons = assert_calibration_cohort_isolated(
            observations, evaluation_family_ids=evaluation_family_ids, krippendorff_alpha=krippendorff_alpha
        )
        reasons = list(iso_reasons)
        if n_fam < f_min:
            reasons.append(f"insufficient_families:{n_fam}<{f_min}")
        if reasons:
            return _fail_closed_cert(
                modality=modality, criticality=criticality, alpha=a, delta=d, bound=b,
                family_count=n_fam, min_family_count=f_min, strata_count=strata_count, min_coverage=min_cov,
                reasons=reasons, pol_version=pol_version, gate_epoch=gate_epoch, verifier_sha=verifier_sha,
                model_sha=model_sha, calibrator_kind=calibrator_kind,
                krippendorff_alpha=_dec(krippendorff_alpha) if krippendorff_alpha is not None else None, cohort_isolated=iso_ok,
            )
        best: CalibrationCertificate | None = None
        for lam in sorted({o.score for o in observations} | {0.0, 1.0}, reverse=True):
            if lam >= 1.0:
                continue
            marg, sel, cov = _family_losses_at(grouped, lam, b)
            # Under strict `score > lam`, lam == max(score) accepts nothing; skip downward.
            if not sel:
                continue
            emp_m = sum(marg, Decimal("0")) / Decimal(n_fam)
            emp_s = sum(sel, Decimal("0")) / Decimal(len(sel))
            use_wsr = method == "cluster_ltt_wsr" and n_fam >= 500 and emp_m > Decimal("0")
            if method == "cluster_ltt_cp":
                ucb_m = clopper_pearson_ucb(sum(1 for x in marg if x > Decimal("0")), n_fam, delta_s) * b
                ucb_s = clopper_pearson_ucb(sum(1 for x in sel if x > Decimal("0")), len(sel), delta_s) * b
            elif use_wsr:
                ucb_m, ucb_s = wsr_ucb(marg, delta_s, b), wsr_ucb(sel, delta_s, b)
            else:
                ucb_m, ucb_s = hoeffding_bentkus_ucb(marg, delta_s, b), hoeffding_bentkus_ucb(sel, delta_s, b)
            if ucb_m > a:
                break
            if ucb_s <= a and cov >= min_cov:
                best = CalibrationCertificate(
                    modality=modality, criticality=criticality, pol_version=pol_version, gate_epoch=gate_epoch,
                    verifier_sha=verifier_sha, model_sha=model_sha, calibrator_kind=calibrator_kind,
                    method="cluster_ltt_wsr" if use_wsr else ("cluster_ltt_cp" if method == "cluster_ltt_cp" else "cluster_ltt_hb"),
                    alpha=_ceil6(a), delta=_ceil6(d), bound=_ceil6(b),
                    threshold_lambda=_ceil6(Decimal(str(lam))), threshold_review=_ceil6(Decimal(str(lam))),
                    narrowing_lambda=None, marginal_risk_ucb=_ceil6(ucb_m), selected_risk_ucb=_ceil6(ucb_s),
                    empirical_marginal_risk=_ceil6(emp_m), empirical_selected_risk=_ceil6(emp_s),
                    coverage=_floor6(cov), min_coverage=_ceil6(min_cov), family_count=n_fam, min_family_count=f_min,
                    strata_count=strata_count,
                    krippendorff_alpha=_floor6(_dec(krippendorff_alpha)) if krippendorff_alpha is not None else None,
                    cohort_isolated=True, status="active", drift_stage="green",
                )
        if best is not None:
            return best
        return _fail_closed_cert(
            modality=modality, criticality=criticality, alpha=a, delta=d, bound=b,
            family_count=n_fam, min_family_count=f_min, strata_count=strata_count, min_coverage=min_cov,
            reasons=("ltt_or_selective_barrier_failed",), pol_version=pol_version, gate_epoch=gate_epoch,
            verifier_sha=verifier_sha, model_sha=model_sha, calibrator_kind=calibrator_kind,
            krippendorff_alpha=_dec(krippendorff_alpha) if krippendorff_alpha is not None else None, cohort_isolated=True,
        )


class MondrianCalibrator:
    """Stratified `(modality, criticality)` certificates with zero fallback for critical strata."""

    def __init__(self, certificates: Mapping[tuple[str, str], CalibrationCertificate]) -> None:
        self.certificates = dict(certificates)

    @classmethod
    def fit(
        cls, observations: Sequence[CalibrationObservation], *,
        alpha_by_criticality: Mapping[str, Decimal | float] | None = None,
        delta: Decimal | float = Decimal("0.05"), bound: Decimal | float = Decimal("1.0"),
        min_coverage: Decimal | float = Decimal("0.25"), method: str = "cluster_ltt_hb",
        evaluation_family_ids: Iterable[str] = (), krippendorff_alpha: Decimal | float | None = None,
        pol_version: str = _ZERO_SHA, gate_epoch: int = 1, verifier_sha: str = _ZERO_SHA,
        model_sha: str = _ZERO_SHA, calibrator_kind: str = "beta",
    ) -> "MondrianCalibrator":
        alphas = alpha_by_criticality or {"critical_numeric": Decimal("0.02"), "non_critical_text": Decimal("0.05")}
        buckets: dict[tuple[str, str], list[CalibrationObservation]] = defaultdict(list)
        for obs in observations:
            buckets[(obs.modality, obs.criticality)].append(obs)
        s_count = max(1, len(buckets))
        certs = {
            (mod, crit): ClusterLTT.fit(
                rows, alpha=alphas.get(crit, Decimal("0.02")), delta=delta, bound=bound, strata_count=s_count,
                min_coverage=min_coverage, method=method, modality=mod, criticality=crit,
                evaluation_family_ids=evaluation_family_ids, krippendorff_alpha=krippendorff_alpha,
                pol_version=pol_version, gate_epoch=gate_epoch, verifier_sha=verifier_sha,
                model_sha=model_sha, calibrator_kind=calibrator_kind,
            )
            for (mod, crit), rows in sorted(buckets.items())
        }
        return cls(certs)

    def certificate_for(self, stratum: tuple[str, str]) -> CalibrationCertificate:
        if stratum in self.certificates:
            return self.certificates[stratum]
        mod, crit = stratum
        return _fail_closed_cert(
            modality=mod, criticality=crit, alpha=Decimal("0.02"), delta=Decimal("0.05"), bound=Decimal("1.0"),
            family_count=0, min_family_count=min_families_for_ltt(Decimal("0.02"), strata_count=max(1, len(self.certificates))),
            strata_count=max(1, len(self.certificates)), min_coverage=Decimal("0.25"),
            reasons=("missing_stratum_certificate",),
        )

    def invalidate_for_verifier(self, active_verifier_sha: str) -> "MondrianCalibrator":
        return MondrianCalibrator({k: c.invalidate_for_verifier(active_verifier_sha) for k, c in self.certificates.items()})


@dataclass(frozen=True)
class ConformalCalibrator:
    """Strict `c > λ` exact-Decimal risk control threshold selector."""

    threshold: float
    alpha: float
    sample_count: int
    bound: float = 1.0
    empirical_risk: float = 0.0

    @classmethod
    def fit(cls, samples: Sequence[tuple[float, float | Decimal]], *, alpha: float = 0.02, bound: float = 1.0) -> "ConformalCalibrator":
        if not 0.0 < alpha < 1.0:
            raise ValueError("alpha must be in (0, 1)")
        if bound <= 0.0:
            raise ValueError("bound must be positive")
        n, a_d, b_d = len(samples), _dec(alpha), _dec(bound)
        if n == 0 or b_d > a_d * Decimal(n + 1):
            return cls(threshold=1.0, alpha=alpha, sample_count=n, bound=bound, empirical_risk=bound)
        cleaned = [(_clamp01_float(c), max(Decimal("0"), min(b_d, _dec(loss)))) for c, loss in samples]
        for lam in sorted({c for c, _ in cleaned} | {1.0}):
            accepted = [loss for c, loss in cleaned if c > lam]
            if (sum(accepted, Decimal("0")) + b_d) <= a_d * Decimal(n + 1):
                emp = float(sum(accepted, Decimal("0")) / Decimal(len(accepted))) if accepted else 0.0
                return cls(threshold=round(lam, 4), alpha=alpha, sample_count=n, bound=bound, empirical_risk=round(emp, 4))
        return cls(threshold=1.0, alpha=alpha, sample_count=n, bound=bound, empirical_risk=0.0)

    def should_accept(self, confidence: float) -> bool:
        return self.threshold < 1.0 and _clamp01_float(confidence) > self.threshold

    def to_dict(self) -> dict[str, Any]:
        return dict(threshold=self.threshold, alpha=self.alpha, sample_count=self.sample_count, bound=self.bound, empirical_risk=self.empirical_risk)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ConformalCalibrator":
        return cls(threshold=float(data["threshold"]), alpha=float(data["alpha"]), sample_count=int(data["sample_count"]),
                   bound=float(data.get("bound", 1.0)), empirical_risk=float(data.get("empirical_risk", 0.0)))


__all__ = [
    "ALLOWED_CALIBRATION_COHORTS", "CalibrationCertificate", "CalibrationObservation",
    "ClusterConformalRiskControl", "ClusterLTT", "ConformalCalibrator",
    "FORBIDDEN_CALIBRATION_COHORTS", "KRIPPEN_MIN", "LOSS_MATRIX_DECIMAL",
    "MondrianCalibrator", "assert_calibration_cohort_isolated", "cell_loss_decimal",
    "clopper_pearson_ucb", "hb_p_value", "hoeffding_bentkus_ucb", "incomplete_beta",
    "min_families_for_crc", "min_families_for_ltt", "wsr_ucb",
]
