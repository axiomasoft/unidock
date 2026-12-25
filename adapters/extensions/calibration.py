"""Bridge connecting DomainModule v2 results to Mondrian Cluster CRC calibration."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from decimal import Decimal
from typing import Any

from adapters.ocr.cascade.calibration import (
    CalibrationCertificate,
    CalibrationObservation,
    ClusterConformalRiskControl,
)


def calibrate_domain_module_crc(
    observations: Sequence[CalibrationObservation],
    *,
    modality: str = "domain_module",
    criticality: str = "critical_numeric",
    alpha: Decimal = Decimal("0.02"),
    bound: Decimal = Decimal("1.0"),
    min_coverage: Decimal = Decimal("0.0"),
    evaluation_family_ids: Iterable[str] = (),
    krippendorff_alpha: Decimal | None = None,
    gate_epoch: int = 1,
    verifier_sha: str = "0" * 64,
    model_sha: str = "0" * 64,
) -> CalibrationCertificate:
    """Fits exact Decimal cluster-level CRC over whole `family_id` groups."""
    return ClusterConformalRiskControl.fit(
        observations,
        alpha=alpha,
        bound=bound,
        min_coverage=min_coverage,
        modality=modality,
        criticality=criticality,
        evaluation_family_ids=evaluation_family_ids,
        krippendorff_alpha=krippendorff_alpha,
        gate_epoch=gate_epoch,
        verifier_sha=verifier_sha,
        model_sha=model_sha,
        calibrator_kind="none",
    )
