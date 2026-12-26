"""Table detection segment, grid proposal, filter trace, and verdict contracts."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

P_VEC_DEFAULT = 0.98


@dataclass(frozen=True)
class Segment:
    """Oriented horizontal or vertical line segment from PDF vectors or CV extraction."""

    orientation: str  # "H" | "V"
    x0: float
    y0: float
    x1: float
    y1: float
    thickness: float = 1.0
    kind: str = "stroke"
    dashed: bool = False
    prob: float = P_VEC_DEFAULT
    source: str = "vec"

    @property
    def length(self) -> float:
        return (self.x1 - self.x0) if self.orientation == "H" else (self.y1 - self.y0)

    @property
    def coord(self) -> float:
        return 0.5 * (self.y0 + self.y1) if self.orientation == "H" else 0.5 * (self.x0 + self.x1)


@dataclass(frozen=True)
class StageTrace:
    """Per-stage diagnostic trace emitted by GridFilterPipeline."""

    stage: str
    action: str  # "keep" | "modify" | "split" | "drop"
    reason: str
    before_count: int = 0
    after_count: int = 0
    metrics: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class GridProposal:
    """Mutable-free candidate table grid passed through GridFilterPipeline stages."""

    xs: tuple[int, ...]
    ys: tuple[int, ...]
    rects: tuple[tuple[int, int, int, int], ...]
    source: str = "ruled"
    backend: str = "cv"
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class GateVerdict:
    """Pass/fail decision returned by a table quality or geometry gate."""

    passed: bool
    gate: str
    reason: str
    metrics: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class TableGrid:
    """Final verified table grid emitted by TableRecognitionPipeline."""

    xs: tuple[int, ...]
    ys: tuple[int, ...]
    rects: tuple[tuple[int, int, int, int], ...]
    source: str
    traces: tuple[StageTrace, ...] = ()
    verdict: GateVerdict | None = None
    meta: dict[str, Any] = field(default_factory=dict)


__all__ = [
    "GateVerdict",
    "GridProposal",
    "P_VEC_DEFAULT",
    "Segment",
    "StageTrace",
    "TableGrid",
]
