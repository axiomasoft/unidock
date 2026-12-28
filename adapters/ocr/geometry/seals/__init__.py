"""Unified SealPipeline composing chromatic extraction, filtering, and monochrome ring detection."""

from __future__ import annotations

from dataclasses import dataclass

from PIL import Image

from adapters.ocr.contracts.page import SealCandidate
from adapters.ocr.geometry.config import SealPolicy
from adapters.ocr.geometry.seals.chromatic import (
    extract_chromatic_seals,
    is_cursive_signature_candidate,
    merge_nearby_seals,
)
from adapters.ocr.geometry.seals.filters import filter_chromatic_seals
from adapters.ocr.geometry.seals.monochrome import detect_monochrome_circular_seals


@dataclass(frozen=True)
class SealPipeline:
    """Composable seal detection pipeline with zero cyclic imports."""

    policy: SealPolicy = SealPolicy()

    def detect(
        self,
        rgb: Image.Image,
        mask: bytes,
        *,
        chromatic_triggered: bool,
    ) -> tuple[SealCandidate, ...]:
        w, h = rgb.size
        seals: tuple[SealCandidate, ...] = ()
        if chromatic_triggered:
            raw = extract_chromatic_seals(mask, w, h, policy=self.policy)
            seals = filter_chromatic_seals(raw, mask, w, h, policy=self.policy)
        if min(w, h) >= self.policy.min_full_page_dim:
            mono = detect_monochrome_circular_seals(
                rgb.convert("L"),
                exclude_boxes=[s.bbox for s in seals],
                seal_cls=SealCandidate,
                policy=self.policy,
            )
            if mono:
                seals = (*seals, *mono)
        return seals


__all__ = [
    "SealPipeline",
    "detect_monochrome_circular_seals",
    "extract_chromatic_seals",
    "filter_chromatic_seals",
    "is_cursive_signature_candidate",
    "merge_nearby_seals",
]
