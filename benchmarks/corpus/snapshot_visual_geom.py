"""Thin compatibility re-export facade for adapters.ocr.assembly.page_blocks geometry helpers."""

from adapters.ocr.assembly.page_blocks import (
    _DASH_TOKENS,
    _assign_block_role,
    _group_ocr_lines,
    _has_numeric_value,
    _horiz_overlap_ratio,
    _join_block_lines,
    _parse_crop,
    classify_cell_decimal,
    extract_cell_reading,
    pdf_mpt_poly_to_visual_bbox,
    poly_bbox_mpt,
    to_upright_bbox,
    union_bbox,
)

__all__ = [
    "_DASH_TOKENS",
    "_assign_block_role",
    "_group_ocr_lines",
    "_has_numeric_value",
    "_horiz_overlap_ratio",
    "_join_block_lines",
    "_parse_crop",
    "classify_cell_decimal",
    "extract_cell_reading",
    "pdf_mpt_poly_to_visual_bbox",
    "poly_bbox_mpt",
    "to_upright_bbox",
    "union_bbox",
]
