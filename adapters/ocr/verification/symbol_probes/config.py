"""Immutable policy for symbol verification probes and second-voice arbitration."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SymbolProbePolicy:
    """Thresholds controlling superscript CC, slashed diameter, and multi-voice probes."""

    dark_threshold: int = 175
    eslav_min_conf: float = 0.90
    eslav_min_margin: float = 0.50
    eslav_sup_min_conf: float = 0.80
    eslav_min_len_ratio: float = 0.70
    max_lines: int = 6
    tess_sup_min_conf: float = 50.0
    v6_num_min_conf: float = 0.85
    v6_num_confirm_eslav_min_conf: float = 0.80
    v6_num_min_similarity: float = 0.85
    v6_num_override_min_conf: float = 0.92
    dual_digit_min_conf: float = 0.95
    dual_digit_min_margin: float = 0.05


__all__ = ["SymbolProbePolicy"]
