"""Cascade scheme and policy contracts shared across engines, config, and cascade."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import math
from typing import Any


class CascadeScheme(str, Enum):
    CPU_ONLY = "cpu-only"
    CPU_HYBRID_AGENT = "cpu-hybrid-agent"
    GPU_HYBRID = "gpu-hybrid"


ALLOWED_GRC_K: frozenset[int] = frozenset({1, 3, 5})


@dataclass(frozen=True)
class CascadePolicy:
    scheme: CascadeScheme = CascadeScheme.CPU_ONLY
    threshold: float = 0.85
    calibrator: Any | None = None
    certificates: dict[tuple[str, str], Any] | None = None
    modality: str = "pdf_scan"
    drift_monitor: Any | None = None
    grc_k: int = 3
    max_escalations_per_page: int = 16
    gpu_available: bool = False
    agent_grant: bool = False
    preferred_gpu_engine: str = "vlm_gpu"
    preferred_agent: str = "agy"
    evidence_dpi: int = 300
    budget_usd8: int | None = None
    streaming_adp_ht: bool = False

    def __post_init__(self) -> None:
        if self.grc_k not in ALLOWED_GRC_K:
            raise ValueError(f"invalid_grc_k:{self.grc_k}")
        values: list[float] = [self.threshold]
        if self.calibrator is not None:
            raw = getattr(self.calibrator, "effective_lambda", None)
            values.append(float(raw if raw is not None else self.calibrator.threshold))
        for cert in (self.certificates or {}).values():
            values.append(float(cert.effective_lambda))
        for v in values:
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not 0.0 <= v <= 1.0:
                raise ValueError("invalid_threshold")

    def effective_threshold(self) -> float:
        if self.calibrator is not None:
            raw = getattr(self.calibrator, "effective_lambda", None)
            base = float(raw if raw is not None else self.calibrator.threshold)
        else:
            base = self.threshold
        if self.drift_monitor is not None and self.drift_monitor.stage == "red":
            return 1.0
        return base

    def scoring_threshold(self) -> float:
        t = self.effective_threshold()
        return math.inf if t >= 1.0 else t

    def resolve_stratum_thresholds(self, stratum: tuple[str, str]) -> tuple[float, float]:
        """Resolve `(lambda_auto, lambda_review)` for `(modality, criticality)` with fail-closed."""
        if self.drift_monitor is not None and self.drift_monitor.stage == "red":
            return (1.0, 1.0)
        if self.certificates is not None:
            cert = self.certificates.get(stratum)
            if cert is None or cert.status in ("fail_closed", "revoked") or cert.drift_stage == "red":
                return (1.0, 1.0)
            lam_auto = float(cert.effective_lambda)
            lam_rev = min(lam_auto, float(cert.threshold_review))
            return (math.inf if lam_auto >= 1.0 else lam_auto, math.inf if lam_rev >= 1.0 else lam_rev)
        t = self.scoring_threshold()
        return (t, t)


__all__ = ["ALLOWED_GRC_K", "CascadePolicy", "CascadeScheme"]
