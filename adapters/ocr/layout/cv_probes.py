"""Thin compatibility re-export facade for slanted CV vertical probes."""

from adapters.ocr.detection.channels.cv_lines import (
    SHEAR_SLOPES,
    _sharp_slanted_columns,
    probe_band_vertical_axes,
    probe_tilted_vertical_axes,
    sheared_v_prob,
)

__all__ = [
    "SHEAR_SLOPES",
    "_sharp_slanted_columns",
    "probe_band_vertical_axes",
    "probe_tilted_vertical_axes",
    "sheared_v_prob",
]
