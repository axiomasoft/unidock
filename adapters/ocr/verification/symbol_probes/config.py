"""Immutable policy for symbol verification probes and second-voice arbitration."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SymbolProbePolicy:
    """Thresholds controlling superscript CC, slashed diameter, and eslav 2nd-voice probes."""

    dark_threshold: int = 175
    eslav_min_conf: float = 0.90
    eslav_min_margin: float = 0.50
    eslav_sup_min_conf: float = 0.80
    eslav_min_len_ratio: float = 0.70
    max_lines: int = 6
    tess_sup_min_conf: float = 50.0


__all__ = ["SymbolProbePolicy"]
