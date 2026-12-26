"""Thin compatibility facade delegating to adapters.ocr.verification.symbol_probes (no global cache)."""

from adapters.ocr.verification.symbol_probes.superscript import _SUP_MAP  # noqa: F401
from adapters.ocr.verification.symbol_probes import (
    find_raised_superscript_comps,
    has_slashed_diameter_cc,
    prefer_eslav_second_voice,
    probe_superscript_cc,
    recognize_eslav_lines,
    restore_slashed_diameter,
    tight_ink_line_crops,
)

__all__ = [
    "find_raised_superscript_comps",
    "has_slashed_diameter_cc",
    "prefer_eslav_second_voice",
    "probe_superscript_cc",
    "recognize_eslav_lines",
    "restore_slashed_diameter",
    "tight_ink_line_crops",
]
