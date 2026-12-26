"""Thin compatibility re-export facade for adapters.ocr.detection.filters component pipeline."""

from adapters.ocr.detection.filters import (
    GridFilterPipeline,
    is_outer_drawing_frame,
    passes_table_quality_gate,
    ruled_component_tables,
)

__all__ = [
    "GridFilterPipeline",
    "is_outer_drawing_frame",
    "passes_table_quality_gate",
    "ruled_component_tables",
]
