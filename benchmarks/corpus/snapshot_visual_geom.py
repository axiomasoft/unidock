"""Thin compatibility re-export facade for adapters.ocr.assembly.page_blocks geometry helpers."""

from adapters.ocr.assembly.page_blocks import (
    classify_cell_decimal,
    extract_cell_reading,
    pdf_mpt_poly_to_visual_bbox,
    poly_bbox_mpt,
    to_upright_bbox,
    union_bbox,
)

__all__ = [
    "classify_cell_decimal",
    "extract_cell_reading",
    "pdf_mpt_poly_to_visual_bbox",
    "poly_bbox_mpt",
    "to_upright_bbox",
    "union_bbox",
]
