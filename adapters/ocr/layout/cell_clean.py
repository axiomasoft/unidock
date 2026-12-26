"""Compatibility re-export shim for adapters.ocr.verification.cell_clean."""

from adapters.ocr.verification.cell_clean import (
    CellCleanPolicy,
    DARK_THRESHOLD,
    clean_cell_once,
    has_edge_ink_bleed,
    inset_crop,
    is_single_text_line,
    strip_cell_borders,
)

__all__ = [
    "CellCleanPolicy",
    "DARK_THRESHOLD",
    "clean_cell_once",
    "has_edge_ink_bleed",
    "inset_crop",
    "is_single_text_line",
    "strip_cell_borders",
]
