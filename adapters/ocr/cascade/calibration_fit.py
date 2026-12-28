"""Cluster-CRC, Cluster-LTT, MondrianCalibrator, and ConformalCalibrator fitting implementations."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from adapters.ocr.cascade.risk_bounds import (
    _ceil6,
    _dec,
    _floor6,
    clopper_pearson_ucb,
    hoeffding_bentkus_ucb,
    min_families_for_crc,
    min_families_for_ltt,
    wsr_ucb,
)

_ZERO_SHA = "0" * 64


def _clamp01_float(value: float) -> float:
    if isinstance(value, bool) or not math.isfinite(value):
        return 0.0
    return max(0.0, min(1.0, float(value)))


def _group_by_family(observations: Sequence[Any]) -> dict[str, list[Any]]:
    grouped: dict[str, list[Any]] = defaultdict(list)
    for obs in observations:
        grouped[obs.family_id].append(obs)
    return grouped


def _family_losses_at(
    grouped: Mapping[str, list[Any]], lam: float, bound: Decimal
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
        cls,
        observations: Sequence[Any],
        *,
        alpha: Decimal | float = Decimal("0.02"),
        bound: Decimal | float = Decimal("1.0"),
        min_coverage: Decimal | float = Decimal("0.0"),
        modality: str = "pdf_scan",
        criticality: str = "critical_numeric",
        evaluation_family_ids: Iterable[str] = (),
        krippendorff_alpha: Decimal | float | None = None,
        pol_version: str = _ZERO_SHA,
        gate_epoch: int = 1,
        verifier_sha: str = _ZERO_SHA,
        model_sha: str = _ZERO_SHA,
        calibrator_kind: str = "beta",
    ):
        from adapters.ocr.cascade.calibration import (
            CalibrationCertificate,
            _fail_closed_cert,
            assert_calibration_cohort_isolated,
        )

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
                modality=modality,
                criticality=criticality,
                alpha=a,
                delta=Decimal("0.05"),
                bound=b,
                family_count=n_fam,
                min_family_count=f_min,
                strata_count=1,
                min_coverage=min_cov,
                reasons=reasons,
                pol_version=pol_version,
                gate_epoch=gate_epoch,
                verifier_sha=verifier_sha,
                model_sha=model_sha,
                calibrator_kind=calibrator_kind,
                krippendorff_alpha=_dec(krippendorff_alpha) if krippendorff_alpha is not None else None,
                cohort_isolated=iso_ok,
            )
        for lam in sorted({o.score for o in observations} | {0.0, 1.0}):
            marg, sel, cov = _family_losses_at(grouped, lam, b)
            sum_m = sum(marg, Decimal("0"))
            if (sum_m + b) <= a * Decimal(n_fam + 1) and cov >= min_cov:
                emp_m = sum_m / Decimal(n_fam)
                emp_s = (sum(sel, Decimal("0")) / Decimal(len(sel))) if sel else Decimal("0")
                return CalibrationCertificate(
                    modality=modality,
                    criticality=criticality,
                    pol_version=pol_version,
                    gate_epoch=gate_epoch,
                    verifier_sha=verifier_sha,
                    model_sha=model_sha,
                    calibrator_kind=calibrator_kind,
                    method="cluster_crc",
                    alpha=_ceil6(a),
                    delta=Decimal("0.050000"),
                    bound=_ceil6(b),
                    threshold_lambda=_ceil6(Decimal(str(lam))),
                    threshold_review=_ceil6(Decimal(str(lam))),
                    narrowing_lambda=None,
                    marginal_risk_ucb=_ceil6((sum_m + b) / Decimal(n_fam + 1)),
                    selected_risk_ucb=_ceil6(emp_s),
                    empirical_marginal_risk=_ceil6(emp_m),
                    empirical_selected_risk=_ceil6(emp_s),
                    coverage=_floor6(cov),
                    min_coverage=_ceil6(min_cov),
                    family_count=n_fam,
                    min_family_count=f_min,
                    strata_count=1,
                    krippendorff_alpha=_floor6(_dec(krippendorff_alpha)) if krippendorff_alpha is not None else None,
                    cohort_isolated=True,
                    status="active",
                    drift_stage="green",
                )
        return _fail_closed_cert(
            modality=modality,
            criticality=criticality,
            alpha=a,
            delta=Decimal("0.05"),
            bound=b,
            family_count=n_fam,
            min_family_count=f_min,
            strata_count=1,
            min_coverage=min_cov,
            reasons=("no_feasible_crc_threshold",),
            pol_version=pol_version,
            gate_epoch=gate_epoch,
            verifier_sha=verifier_sha,
            model_sha=model_sha,
            calibrator_kind=calibrator_kind,
            krippendorff_alpha=_dec(krippendorff_alpha) if krippendorff_alpha is not None else None,
            cohort_isolated=True,
        )


class ClusterLTT:
    """Mondrian Cluster-LTT (HB/CP/WSR + FST + second barrier on selective risk R^sel)."""

    @classmethod
    def fit(
        cls,
        observations: Sequence[Any],
        *,
        alpha: Decimal | float = Decimal("0.02"),
        delta: Decimal | float = Decimal("0.05"),
        bound: Decimal | float = Decimal("1.0"),
        strata_count: int = 1,
        min_coverage: Decimal | float = Decimal("0.25"),
        method: str = "cluster_ltt_hb",
        modality: str = "pdf_scan",
        criticality: str = "critical_numeric",
        evaluation_family_ids: Iterable[str] = (),
        krippendorff_alpha: Decimal | float | None = None,
        pol_version: str = _ZERO_SHA,
        gate_epoch: int = 1,
        verifier_sha: str = _ZERO_SHA,
        model_sha: str = _ZERO_SHA,
        calibrator_kind: str = "beta",
    ):
        from adapters.ocr.cascade.calibration import (
            CalibrationCertificate,
            _fail_closed_cert,
            assert_calibration_cohort_isolated,
        )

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
                modality=modality,
                criticality=criticality,
                alpha=a,
                delta=d,
                bound=b,
                family_count=n_fam,
                min_family_count=f_min,
                strata_count=strata_count,
                min_coverage=min_cov,
                reasons=reasons,
                pol_version=pol_version,
                gate_epoch=gate_epoch,
                verifier_sha=verifier_sha,
                model_sha=model_sha,
                calibrator_kind=calibrator_kind,
                krippendorff_alpha=_dec(krippendorff_alpha) if krippendorff_alpha is not None else None,
                cohort_isolated=iso_ok,
            )
        best = None
        for lam in sorted({o.score for o in observations} | {0.0, 1.0}, reverse=True):
            if lam >= 1.0:
                continue
            marg, sel, cov = _family_losses_at(grouped, lam, b)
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
                    modality=modality,
                    criticality=criticality,
                    pol_version=pol_version,
                    gate_epoch=gate_epoch,
                    verifier_sha=verifier_sha,
                    model_sha=model_sha,
                    calibrator_kind=calibrator_kind,
                    method="cluster_ltt_wsr"
                    if use_wsr
                    else ("cluster_ltt_cp" if method == "cluster_ltt_cp" else "cluster_ltt_hb"),
                    alpha=_ceil6(a),
                    delta=_ceil6(d),
                    bound=_ceil6(b),
                    threshold_lambda=_ceil6(Decimal(str(lam))),
                    threshold_review=_ceil6(Decimal(str(lam))),
                    narrowing_lambda=None,
                    marginal_risk_ucb=_ceil6(ucb_m),
                    selected_risk_ucb=_ceil6(ucb_s),
                    empirical_marginal_risk=_ceil6(emp_m),
                    empirical_selected_risk=_ceil6(emp_s),
                    coverage=_floor6(cov),
                    min_coverage=_ceil6(min_cov),
                    family_count=n_fam,
                    min_family_count=f_min,
                    strata_count=strata_count,
                    krippendorff_alpha=_floor6(_dec(krippendorff_alpha)) if krippendorff_alpha is not None else None,
                    cohort_isolated=True,
                    status="active",
                    drift_stage="green",
                )
        if best is not None:
            return best
        return _fail_closed_cert(
            modality=modality,
            criticality=criticality,
            alpha=a,
            delta=d,
            bound=b,
            family_count=n_fam,
            min_family_count=f_min,
            strata_count=strata_count,
            min_coverage=min_cov,
            reasons=("ltt_or_selective_barrier_failed",),
            pol_version=pol_version,
            gate_epoch=gate_epoch,
            verifier_sha=verifier_sha,
            model_sha=model_sha,
            calibrator_kind=calibrator_kind,
            krippendorff_alpha=_dec(krippendorff_alpha) if krippendorff_alpha is not None else None,
            cohort_isolated=True,
        )


class MondrianCalibrator:
    """Stratified `(modality, criticality)` certificates with zero fallback for critical strata."""

    def __init__(self, certificates: Mapping[tuple[str, str], Any]) -> None:
        self.certificates = dict(certificates)

    @classmethod
    def fit(
        cls,
        observations: Sequence[Any],
        *,
        alpha_by_criticality: Mapping[str, Decimal | float] | None = None,
        delta: Decimal | float = Decimal("0.05"),
        bound: Decimal | float = Decimal("1.0"),
        min_coverage: Decimal | float = Decimal("0.25"),
        method: str = "cluster_ltt_hb",
        evaluation_family_ids: Iterable[str] = (),
        krippendorff_alpha: Decimal | float | None = None,
        pol_version: str = _ZERO_SHA,
        gate_epoch: int = 1,
        verifier_sha: str = _ZERO_SHA,
        model_sha: str = _ZERO_SHA,
        calibrator_kind: str = "beta",
    ) -> MondrianCalibrator:
        alphas = alpha_by_criticality or {"critical_numeric": Decimal("0.02"), "non_critical_text": Decimal("0.05")}
        buckets: dict[tuple[str, str], list[Any]] = defaultdict(list)
        for obs in observations:
            buckets[(obs.modality, obs.criticality)].append(obs)
        s_count = max(1, len(buckets))
        certs = {
            (mod, crit): ClusterLTT.fit(
                rows,
                alpha=alphas.get(crit, Decimal("0.02")),
                delta=delta,
                bound=bound,
                strata_count=s_count,
                min_coverage=min_coverage,
                method=method,
                modality=mod,
                criticality=crit,
                evaluation_family_ids=evaluation_family_ids,
                krippendorff_alpha=krippendorff_alpha,
                pol_version=pol_version,
                gate_epoch=gate_epoch,
                verifier_sha=verifier_sha,
                model_sha=model_sha,
                calibrator_kind=calibrator_kind,
            )
            for (mod, crit), rows in sorted(buckets.items())
        }
        return cls(certs)

    def certificate_for(self, stratum: tuple[str, str]):
        from adapters.ocr.cascade.calibration import _fail_closed_cert

        if stratum in self.certificates:
            return self.certificates[stratum]
        mod, crit = stratum
        return _fail_closed_cert(
            modality=mod,
            criticality=crit,
            alpha=Decimal("0.02"),
            delta=Decimal("0.05"),
            bound=Decimal("1.0"),
            family_count=0,
            min_family_count=min_families_for_ltt(Decimal("0.02"), strata_count=max(1, len(self.certificates))),
            strata_count=max(1, len(self.certificates)),
            min_coverage=Decimal("0.25"),
            reasons=("missing_stratum_certificate",),
        )

    def invalidate_for_verifier(self, active_verifier_sha: str) -> MondrianCalibrator:
        return MondrianCalibrator(
            {k: c.invalidate_for_verifier(active_verifier_sha) for k, c in self.certificates.items()}
        )


@dataclass(frozen=True)
class ConformalCalibrator:
    """Strict `c > λ` exact-Decimal risk control threshold selector."""

    threshold: float
    alpha: float
    sample_count: int
    bound: float = 1.0
    empirical_risk: float = 0.0

    @classmethod
    def fit(
        cls, samples: Sequence[tuple[float, float | Decimal]], *, alpha: float = 0.02, bound: float = 1.0
    ) -> ConformalCalibrator:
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
                return cls(
                    threshold=round(lam, 4), alpha=alpha, sample_count=n, bound=bound, empirical_risk=round(emp, 4)
                )
        return cls(threshold=1.0, alpha=alpha, sample_count=n, bound=bound, empirical_risk=0.0)

    def should_accept(self, confidence: float) -> bool:
        return self.threshold < 1.0 and _clamp01_float(confidence) > self.threshold

    def to_dict(self) -> dict[str, Any]:
        return dict(
            threshold=self.threshold,
            alpha=self.alpha,
            sample_count=self.sample_count,
            bound=self.bound,
            empirical_risk=self.empirical_risk,
        )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ConformalCalibrator:
        return cls(
            threshold=float(data["threshold"]),
            alpha=float(data["alpha"]),
            sample_count=int(data["sample_count"]),
            bound=float(data.get("bound", 1.0)),
            empirical_risk=float(data.get("empirical_risk", 0.0)),
        )


__all__ = [
    "ClusterConformalRiskControl",
    "ClusterLTT",
    "ConformalCalibrator",
    "MondrianCalibrator",
    "_clamp01_float",
    "_family_losses_at",
    "_group_by_family",
]
