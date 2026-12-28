"""Immutable policies for CV line extraction and GridFilterPipeline stages."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class CvLinePolicy:
    """Thresholds for morphological CV line extraction and slanted vertical gap probing."""

    max_work_dim: int = 1800
    max_cols: int = 128
    max_rows: int = 512
    cluster_tol_px: float = 3.5
    wide_gap_ratio: float = 0.18
    header_band_wide_gap_ratio: float = 0.28
    slanted_probe_min_ratio: float = 0.55
    slanted_probe_min_run_ratio: float = 0.30
    slanted_probe_max_cut: float = 0.18
    shear_slopes: tuple[float, ...] = (-0.020, -0.015, -0.010, -0.005, 0.0, 0.005, 0.010, 0.015, 0.020)
    band_slopes: tuple[float, ...] = (-0.015, -0.010, -0.005, 0.0, 0.005, 0.010, 0.015)


@dataclass(frozen=True)
class EdgeTrimPolicy:
    """Outer edge trimming policy preserving geometrically enclosed narrow columns (iter7 fix #1)."""

    col_min_h_avg: float = 0.25
    col_empty_h_avg: float = 0.40
    col_empty_h_max: float = 0.55
    enclosed_v_mean_min: float = 0.65
    enclosed_h_strong_thresh: float = 0.70
    enclosed_h_strong_min_count: int = 2
    row_v_strong_thresh: float = 0.60
    row_min_strong_v: int = 2
    sig_row_outer_v_max: float = 0.35
    sig_row_min_cols: int = 5
    sig_row_strong_frac: float = 0.48


@dataclass(frozen=True)
class PhantomAxisPolicy:
    """Phantom interior axis pruning policy (fixes JOURNAL-001 p3 r14/r15 false split)."""

    h_drop_max_prob: float = 0.25
    h_cut_ratio_max: float = 0.25
    h_cut_max_prob: float = 0.65
    h_cut_avg_prob: float = 0.45
    h_cut_strong_frac: float = 0.50
    body_h_avg_max: float = 0.32
    body_h_strong_thresh: float = 0.60
    body_h_strong_frac: float = 0.45
    body_sub_band_frac: float = 0.50
    body_sub_cut_max: float = 0.12
    v_drop_mean_min: float = 0.12
    v_hdr_rows: int = 5
    v_hdr_strong_min: float = 0.70


@dataclass(frozen=True)
class StackedSplitPolicy:
    """Stacked-table white-gap and divider-free gutter splitting policy."""

    min_ys: int = 5
    empty_row_max_v: float = 0.25
    gap_band_med_ratio: float = 1.15
    gutter_min_v_walls: int = 5
    gutter_inner_v_max: float = 0.20
    gutter_band_med_ratio: float = 0.75
    gutter_neighbor_strong_ratio: float = 0.70
    distinct_banner_min_h_ratio: float = 2.2
    distinct_col_delta_min: int = 2
    distinct_lower_min_strong_v: int = 4


@dataclass(frozen=True)
class QualityGatePolicy:
    """Table quality gate rejecting collapsed mega-grids and signature/sliver artifacts."""

    mega_min_rows: int = 8
    mega_max_rects: int = 4
    mega_rowspan_frac: float = 0.50
    two_row_outer_v_min: float = 0.30
    sliver_col_width_frac: float = 0.015
    min_pop_cells: int = 2
    min_single_row_pop: int = 3
    min_large_pop_ratio: float = 0.12
    borderless_min_multi_col_rows: int = 2
    borderless_min_multi_col_row_ratio: float = 0.50


@dataclass(frozen=True)
class CadFilterPolicy:
    """Geometric CAD floor-plan rejection thresholds."""

    min_rects: int = 8
    min_cols: int = 6
    low_tok_density: float = 0.035
    low_pop_ratio: float = 0.35
    med_pop_ratio: float = 0.48
    garbage_ratio: float = 0.50
    non_grid_ink_ratio: float = 0.55


@dataclass(frozen=True)
class CellTokenNoisePolicy:
    """Reject tiny single-character alphanumeric OCR specks relative to table median height."""

    min_hits: int = 8
    max_speck_height_px: float = 8.0
    max_speck_height_ratio: float = 0.28


@dataclass(frozen=True)
class HorizontalRuledTablePolicy:
    """Detect borderless-column tables separated by repeated wide horizontal rules."""

    min_rules: int = 3
    min_rule_width_ratio: float = 0.55
    max_rule_gap_factor: float = 14.0
    min_river_width_factor: float = 1.8
    max_col_mad_factor: float = 0.45
    min_left_col_rows: int = 3
    first_row_wrap_gap_factor: float = 0.90


__all__ = [
    "CadFilterPolicy",
    "CellTokenNoisePolicy",
    "CvLinePolicy",
    "EdgeTrimPolicy",
    "HorizontalRuledTablePolicy",
    "PhantomAxisPolicy",
    "QualityGatePolicy",
    "StackedSplitPolicy",
]
