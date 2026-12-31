"""Immutable policies for page block assembly, photo gate, and volume consensus."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class AssemblyPolicy:
    """Typed policy controlling visual block assembly, photo rejection, and Pass-2 consensus."""

    min_seal_area_ratio: float = 0.0005
    max_line_height_ratio: float = 0.20
    table_overlap_single: float = 0.60
    table_overlap_total: float = 0.55
    paper_luma_min: int = 190
    paper_chroma_max: int = 30
    paper_ratio_min: float = 0.20
    tinted_paper_luma_min: int = 185
    tinted_paper_peak_min: int = 225
    tinted_paper_chroma_max: int = 55
    photo_med_conf_min: float = 55.0
    photo_strong_alpha_min: int = 3
    photo_strong_alpha_override: int = 5
    consensus_majority_ratio: float = 0.60


@dataclass(frozen=True)
class BlockGroupingPolicy:
    """Geometric thresholds for grouping OCR lines and isolating tabular/caption rows."""

    max_split_gap_factor: float = 1.6
    max_split_gap_min_mpt: float = 14000.0
    tight_merge_gap_factor: float = 1.2
    col_gap_width_ratio: float = 0.08
    same_line_gap_width_ratio: float = 0.14
    horiz_overlap_min: float = 0.35
    wide_row_width_ratio: float = 0.50
    narrow_indent_width_ratio: float = 0.25
    narrow_indent_x_factor: float = 1.5
    wide_to_narrow_max_dy_factor: float = 0.90
    narrow_to_wide_width_ratio: float = 0.65
    narrow_to_wide_min_dy_factor: float = 0.85
    caption_max_height_ratio: float = 0.75
    caption_min_indent_ratio: float = 0.15
    caption_max_width_ratio: float = 0.65
    caption_min_chars: int = 12
    caption_min_gap_factor: float = 0.60


__all__ = ["AssemblyPolicy", "BlockGroupingPolicy"]
