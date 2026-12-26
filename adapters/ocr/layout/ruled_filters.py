"""Thin compatibility re-export facade for adapters.ocr.detection.filters."""

from adapters.ocr.detection.filters import (
    collapse_double_rule_rows,
    is_cad_drawing_region,
    merge_prob_cols as _merge_prob_cols,
    merge_prob_rows as _merge_prob_rows,
    prune_phantom_axes,
    split_stacked_tables,
    trim_table_edges,
)

__all__ = [
    "_merge_prob_cols",
    "_merge_prob_rows",
    "collapse_double_rule_rows",
    "is_cad_drawing_region",
    "prune_phantom_axes",
    "split_stacked_tables",
    "trim_table_edges",
]
