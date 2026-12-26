"""Page-level geometry, seal, and observation result contracts."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class SealCandidate:
    """Detected chromatic or monochrome seal region in page pixel coordinates."""

    bbox: tuple[int, int, int, int]
    chromatic_ratio: float
    confidence: float


@dataclass(frozen=True)
class PageGeometryContext:
    """Preserved deskew/rotation/orientation state across page observation and crop scoring."""

    page_num: int
    raw_size: tuple[int, int]
    rectified_size: tuple[int, int]
    dpi: int
    skew_deg: float = 0.0
    quadrant_cw: int = 0
    fused_matrix: tuple[tuple[float, float, float], ...] = (
        (1.0, 0.0, 0.0),
        (0.0, 1.0, 0.0),
        (0.0, 0.0, 1.0),
    )
    inverse_matrix: tuple[tuple[float, float, float], ...] = (
        (1.0, 0.0, 0.0),
        (0.0, 1.0, 0.0),
        (0.0, 0.0, 1.0),
    )
    evidence_rgb_sha256: str = ""
    transform_dag_sha: str = ""


@dataclass(frozen=True)
class PageObservationResult:
    """Output of a single page observation preserving rectified RGB for downstream critics."""

    records: tuple[dict[str, Any], ...]
    geometry: PageGeometryContext | None = None
    rectified_rgb: Any = None
    seals: tuple[SealCandidate, ...] = ()
    status: str = "OK"


__all__ = ["PageGeometryContext", "PageObservationResult", "SealCandidate"]
