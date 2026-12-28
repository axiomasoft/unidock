"""Seal candidate filtering stage separating real stamps from cursive signatures and frames."""

from __future__ import annotations

from collections.abc import Sequence

from adapters.ocr.contracts.page import SealCandidate
from adapters.ocr.geometry.config import SealPolicy
from adapters.ocr.geometry.seals.chromatic import is_cursive_signature_candidate

_DEFAULT_SEAL_POLICY = SealPolicy()


def filter_chromatic_seals(
    seals: Sequence[SealCandidate],
    mask: bytes,
    w: int,
    h: int,
    *,
    policy: SealPolicy = _DEFAULT_SEAL_POLICY,
) -> tuple[SealCandidate, ...]:
    """Filter full-page chromatic seal boxes rejecting frames and sparse handwritten signatures."""
    if min(w, h) < policy.min_full_page_dim:
        return tuple(seals)
    kept: list[SealCandidate] = []
    for s in seals:
        bx0, by0, bx1, by1 = s.bbox
        bw, bh = max(1, bx1 - bx0), max(1, by1 - by0)
        aspect = max(bw / bh, bh / bw)
        if aspect > policy.max_aspect_ratio:
            continue
        if bw > policy.max_page_frac * w or bh > policy.max_page_frac * h:
            continue
        if s.chromatic_ratio < policy.full_min_chromatic_ratio:
            continue
        if s.chromatic_ratio < 0.055 and aspect > 1.8:
            continue
        if s.chromatic_ratio < policy.signature_ratio_upper and is_cursive_signature_candidate(
            mask, w, s.bbox, policy=policy
        ):
            continue
        kept.append(s)
    return tuple(kept)


__all__ = ["filter_chromatic_seals"]
