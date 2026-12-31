"""Immutable policies for reading arbitration and cell-level retry triggers."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ArbitrationPolicy:
    """Thresholds controlling unified ReadingArbiter selection and verified-repair trust."""

    eslav_min_conf: float = 0.90
    eslav_min_margin: float = 0.50
    eslav_min_len_ratio: float = 0.70
    symbol_min_len_ratio: float = 0.50
    symbol_long_base_chars: int = 25
    prefer_order: tuple[str, ...] = ("cell_symbol", "eslav", "cell_line", "cell_block", "prepared", "ocr")
    border_noise_chars: frozenset[str] = frozenset("|[]()!^")


@dataclass(frozen=True)
class RetryPolicy:
    """Budgets and geometric thresholds for bounded cell-local OCR retry."""

    page_retry_budget: int = 280
    table_retry_budget: int = 220
    min_cell_side_px: int = 18
    max_cell_area_px: int = 1_200_000
    empty_ink_min_sum: int = 35
    narrow_numeric_max_w_px: int = 140
    outside_tol_px: float = 4.0
    empty_promote_min_conf: float = 55.0
    ink_empty_max_pixels: int = 16


@dataclass(frozen=True)
class ColumnCasePolicy:
    """Align single-letter unit case to dominant lowercase-with-superscript siblings in the same column."""

    min_matching_siblings: int = 4
    min_sibling_ratio: float = 0.70
    supers_chars: str = "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻"


@dataclass(frozen=True)
class NumericColumnPolicy:
    """Thresholds detecting pure-integer columns for dual-ONNX single-char disambiguation."""

    min_nonempty_cells: int = 3
    min_integer_ratio: float = 0.60


__all__ = ["ArbitrationPolicy", "ColumnCasePolicy", "NumericColumnPolicy", "RetryPolicy"]
