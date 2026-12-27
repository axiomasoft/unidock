"""Immutable policies for RGB color decomposition and seal detection pipelines."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ColorPolicy:
    """Thresholds for CIELAB chromatic mask, Beer-Lambert MaxRGB, NMF, and NICK."""

    chromatic_threshold: float = 18.0
    chroma_diff_min: int = 14
    seal_area_trigger_ratio: float = 0.002
    nmf_dark_blue_ratio: float = 0.65
    nick_k_default: float = -0.15


@dataclass(frozen=True)
class SealPolicy:
    """Geometric thresholds for chromatic and monochrome circular seal candidates."""

    min_full_page_dim: int = 400
    min_pixels_ratio: float = 0.0003
    min_side_ratio: float = 0.025
    min_chromatic_ratio: float = 0.02
    full_min_chromatic_ratio: float = 0.035
    max_aspect_ratio: float = 2.6
    max_page_frac: float = 0.42
    signature_ratio_upper: float = 0.14
    signature_small_glyph_min: int = 18
    signature_max_cc_frac: float = 0.78
    mono_max_dim: int = 400
    mono_dark_thresh: int = 185
    mono_min_line_len: int = 35
    mono_ring_cov_min: float = 0.78
    mono_quadrant_cov_min: float = 0.65
    mono_max_seals: int = 4


@dataclass(frozen=True)
class SkewPolicy:
    """Guardrails rejecting noisy angle estimates on sparse or unverified pages."""

    sparse_inliers_max: int = 250
    sparse_max_angle_deg: float = 2.5
    sparse_min_proj_gain: float = 1.35
    extreme_angle_deg: float = 12.0
    extreme_min_inliers: int = 400
    extreme_min_proj_gain: float = 1.25


@dataclass(frozen=True)
class OrientationProbePolicy:
    """Preview dimensions for bounded Tesseract 0/90/270 orientation probes."""

    preview_max_dim: int = 1600
    preview_dpi: int = 150


__all__ = ["ColorPolicy", "OrientationProbePolicy", "SealPolicy", "SkewPolicy"]
