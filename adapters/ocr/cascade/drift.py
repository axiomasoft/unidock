"""Online family-level e-CUSUM drift monitor and Podkopaev-Ramdas confidence sequences."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

DEFAULT_PROXY_NAMES: tuple[str, ...] = (
    "z_arith",
    "z_disagr",
    "z_high_risk",
    "z_char_ent",
)
DEFAULT_ETAS: tuple[float, ...] = (5.0, 15.0, 30.0)
AMBER_THRESHOLD = 20.0
RED_THRESHOLD = 200.0


def _clamp01(value: float) -> float:
    if isinstance(value, bool) or not math.isfinite(value):
        return 0.0
    return max(0.0, min(1.0, float(value)))


@dataclass(frozen=True)
class FamilyProxyObservation:
    """Label-free family-aggregated proxies for online e-CUSUM drift detection."""

    family_id: str
    z_arith: float | None = None
    z_disagr: float | None = None
    z_high_risk: float | None = None
    z_char_ent: float | None = None

    def as_map(self) -> dict[str, float]:
        out: dict[str, float] = {}
        for name in DEFAULT_PROXY_NAMES:
            val = getattr(self, name)
            if val is not None and math.isfinite(val):
                out[name] = _clamp01(val)
        return out


@dataclass(frozen=True)
class DriftAction:
    stage: str  # "green" | "amber" | "red"
    e_value: float
    proxy_values: dict[str, float]
    base_lambda: float
    effective_lambda: float
    increment_gate_epoch: bool
    recalibration_required: bool
    duplicate_family_ignored: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "e_value": round(self.e_value, 4),
            "proxy_values": {k: round(v, 4) for k, v in self.proxy_values.items()},
            "base_lambda": round(self.base_lambda, 6),
            "effective_lambda": round(self.effective_lambda, 6),
            "increment_gate_epoch": self.increment_gate_epoch,
            "recalibration_required": self.recalibration_required,
            "duplicate_family_ignored": self.duplicate_family_ignored,
        }


def weighted_crc_narrowing_lambda(
    base_lambda: float,
    weighted_samples: Sequence[tuple[float, float | Decimal, float]],
    *,
    alpha: float = 0.02,
    bound: float = 1.0,
) -> float:
    """Compute strictly narrowing_only W-CRC lambda (`max(base_lambda, lambda_wcrc)`)."""
    b = max(0.0, min(1.0, float(base_lambda)))
    if not weighted_samples:
        return b
    a_d = Decimal(str(alpha))
    bnd = Decimal(str(bound))
    cleaned = [
        (_clamp01(s), max(Decimal("0"), min(bnd, Decimal(str(loss)))), max(0.0, float(w)))
        for s, loss, w in weighted_samples
    ]
    w_sum = sum(w for _, _, w in cleaned)
    if w_sum <= 0.0:
        return 1.0
    for lam in sorted({s for s, _, _ in cleaned if s >= b} | {1.0}):
        if lam >= 1.0:
            return 1.0
        num = sum((Decimal(str(w)) * loss for s, loss, w in cleaned if s > lam), Decimal("0")) + bnd
        den = Decimal(str(w_sum)) + Decimal("1")
        if num <= a_d * den:
            return max(b, lam)
    return 1.0


@dataclass
class FamilyECusumMonitor:
    """Shin-Ramdas linear betting e-CUSUM monitor over 4 label-free proxies per `family_id`."""

    baselines: Mapping[str, float] = field(default_factory=lambda: {name: 0.01 for name in DEFAULT_PROXY_NAMES})
    etas: tuple[float, ...] = DEFAULT_ETAS
    amber_threshold: float = AMBER_THRESHOLD
    red_threshold: float = RED_THRESHOLD
    base_lambda: float = 0.85
    _states: dict[str, list[float]] = field(init=False, default_factory=dict)
    _seen_families: set[str] = field(init=False, default_factory=set)
    _stage: str = field(init=False, default="green")

    def __post_init__(self) -> None:
        if not self.etas or any(e <= 0.0 or not math.isfinite(e) for e in self.etas):
            raise ValueError("invalid_etas")
        if not (0.0 < self.amber_threshold < self.red_threshold):
            raise ValueError("invalid_thresholds")
        self.reset()

    def reset(self) -> None:
        self._states = {name: [1.0 for _ in self.etas] for name in self.baselines}
        self._seen_families = set()
        self._stage = "green"

    @property
    def stage(self) -> str:
        return self._stage

    def proxy_e_values(self) -> dict[str, float]:
        return {name: sum(vals) / len(vals) for name, vals in self._states.items()}

    def current_e_value(self) -> float:
        vals = self.proxy_e_values()
        return max(vals.values()) if vals else 1.0

    def observe(
        self,
        obs: FamilyProxyObservation,
        *,
        weighted_crc_samples: Sequence[tuple[float, float | Decimal, float]] = (),
        alpha: float = 0.02,
    ) -> DriftAction:
        if obs.family_id in self._seen_families:
            eff = 1.0 if self._stage == "red" else self.base_lambda
            return DriftAction(
                self._stage,
                self.current_e_value(),
                self.proxy_e_values(),
                self.base_lambda,
                eff,
                False,
                self._stage == "red",
                True,
            )
        self._seen_families.add(obs.family_id)
        for name, z in obs.as_map().items():
            if name not in self._states:
                continue
            mu0 = max(1e-6, min(0.999999, float(self.baselines[name])))
            st = self._states[name]
            for idx, eta in enumerate(self.etas):
                # Enforce betting constraint 1 + eta_eff * (z - mu0) > 0 for all z in [0, 1].
                eta_eff = min(eta, 0.99 / mu0)
                e_factor = max(1e-12, 1.0 + eta_eff * (z - mu0))
                st[idx] = max(1.0, st[idx]) * e_factor
                # Cap numerical overflow cleanly well above Red threshold.
                if st[idx] > 1e12:
                    st[idx] = 1e12

        p_vals = self.proxy_e_values()
        m_val = max(p_vals.values()) if p_vals else 1.0
        if self._stage == "red" or m_val >= self.red_threshold:
            self._stage = "red"
            return DriftAction("red", m_val, p_vals, self.base_lambda, 1.0, True, True, False)
        if m_val >= self.amber_threshold:
            self._stage = "amber"
            narrow = weighted_crc_narrowing_lambda(self.base_lambda, weighted_crc_samples, alpha=alpha)
            return DriftAction(
                "amber", m_val, p_vals, self.base_lambda, max(self.base_lambda, narrow), False, False, False
            )
        self._stage = "green"
        return DriftAction("green", m_val, p_vals, self.base_lambda, self.base_lambda, False, False, False)


@dataclass
class DelayedLabelConfidenceSequence:
    """Podkopaev-Ramdas time-uniform betting confidence sequence for delayed `rev_*` labels."""

    alpha_target: float = 0.02
    delta: float = 0.05
    _observations: list[float] = field(init=False, default_factory=list)
    _grid: tuple[float, ...] = field(init=False, default_factory=lambda: tuple(i / 200.0 for i in range(201)))

    def observe(self, family_loss: float | Decimal) -> dict[str, Any]:
        x = _clamp01(float(family_loss))
        self._observations.append(x)
        return self.bounds()

    def bounds(self) -> dict[str, Any]:
        n = len(self._observations)
        if n == 0:
            return {"n": 0, "mean": 0.0, "lower": 0.0, "upper": 1.0, "alarm": False}
        thresh = math.log(2.0 / self.delta)
        accepted_mus: list[float] = []
        for mu in self._grid:
            log_k = 0.0
            run_s, run_v = 0.5, 0.25
            for t, x in enumerate(self._observations, 1):
                m_prev = run_s / t
                v_prev = max(1e-5, run_v / (t + 1))
                lam = min(0.5, math.sqrt(max(0.0, 2.0 * thresh / (n * v_prev))))
                # Two-sided predictable betting wealth process.
                sgn = 1.0 if (m_prev - mu) >= 0.0 else -1.0
                if mu <= 0.0 and sgn < 0.0 or mu >= 1.0 and sgn > 0.0:
                    cap = 0.0
                else:
                    lim = 0.9 / max(mu, 1e-6) if sgn > 0.0 else 0.9 / max(1.0 - mu, 1e-6)
                    cap = min(lam, lim)
                fac = 1.0 + sgn * cap * (x - mu)
                log_k += math.log(max(1e-12, fac))
                run_s += x
                run_v += (x - m_prev) ** 2
            if log_k < thresh:
                accepted_mus.append(mu)
        lo = min(accepted_mus) if accepted_mus else 1.0
        hi = max(accepted_mus) if accepted_mus else 1.0
        mean = sum(self._observations) / n
        return {
            "n": n,
            "mean": round(mean, 6),
            "lower": round(lo, 6),
            "upper": round(hi, 6),
            "alarm": lo > self.alpha_target,
        }
