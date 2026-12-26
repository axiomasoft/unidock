"""Cell reading, CTC confidence, verification receipt, and arbitration contracts."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class CtcStats:
    """Decoded or proxy CTC confidence statistics for a single reading."""

    min_margin: float
    mean_margin: float
    mean_entropy: float
    mean_confidence: float

    def to_dict(self) -> dict[str, float]:
        return {
            "min_margin": round(float(self.min_margin), 6),
            "mean_margin": round(float(self.mean_margin), 6),
            "mean_entropy": round(float(self.mean_entropy), 6),
            "mean_confidence": round(float(self.mean_confidence), 6),
        }


@dataclass(frozen=True)
class ReadingCandidate:
    """Single OCR/retry/probe reading candidate for a cell or block."""

    source: str
    text: str
    words: tuple[int, ...] = ()
    confidence: float = 0.0
    ctc_stats: dict[str, float] | None = None
    verified: bool = False
    tier: int = 1
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class VerificationReceipt:
    """Explicit auditable proof returned by symbol probes, retries, and repair rules."""

    verifier: str
    verified: bool
    reason: str
    before_text: str
    after_text: str
    confidence: float = 0.0
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "verifier": self.verifier,
            "verified": bool(self.verified),
            "reason": self.reason,
            "before_text": self.before_text,
            "after_text": self.after_text,
            "confidence": round(float(self.confidence), 6),
            "evidence": dict(self.evidence),
        }


@dataclass(frozen=True)
class ArbitratedReading:
    """Canonical arbitration outcome consumed by assembly, critic, scoring, and projections."""

    winner: str | None
    text: str
    method: str
    resolved_conflict: bool
    raw_conflict: bool
    value_state: str
    confidence: float = 0.0
    receipt: VerificationReceipt | None = None
    alternatives: tuple[str, ...] = ()

    def to_resolution_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "winner": self.winner,
            "method": self.method,
            "resolved_conflict": bool(self.resolved_conflict),
            "raw_conflict": bool(self.raw_conflict),
            "value_state": self.value_state,
            "confidence": round(float(self.confidence), 6),
        }
        if self.receipt is not None:
            out["receipt"] = self.receipt.to_dict()
        return out


@dataclass(frozen=True)
class CellCleanResult:
    """Cached result of cropping and cleaning gridline borders from a single table cell."""

    crop: Any
    gray: Any
    ink_ratio: float
    has_ink: bool
    border_trimmed: tuple[int, int, int, int] = (0, 0, 0, 0)
    is_empty: bool = False


__all__ = [
    "ArbitratedReading",
    "CellCleanResult",
    "CtcStats",
    "ReadingCandidate",
    "VerificationReceipt",
]
