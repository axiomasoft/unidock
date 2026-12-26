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
    photo_med_conf_min: float = 55.0
    photo_strong_alpha_min: int = 3
    consensus_majority_ratio: float = 0.60


__all__ = ["AssemblyPolicy"]
