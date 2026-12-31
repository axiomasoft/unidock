"""Natural photograph gate rejecting non-document scenes without paper background or text."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from PIL import Image

from adapters.ocr.assembly.config import AssemblyPolicy

_DEFAULT_ASSEMBLY_POLICY = AssemblyPolicy()


def is_non_document_photo(
    rgb: Image.Image,
    words: Sequence[Mapping[str, Any]],
    *,
    policy: AssemblyPolicy = _DEFAULT_ASSEMBLY_POLICY,
) -> bool:
    """Return True when an image resembles a natural photo rather than a document page."""
    thumb = rgb.resize((128, 128), Image.Resampling.BILINEAR)
    raw = thumb.tobytes()
    n = 128 * 128
    paper_px = 0
    for i in range(0, len(raw), 3):
        r, g, b = raw[i], raw[i + 1], raw[i + 2]
        lo = min(r, g, b)
        chroma = max(r, g, b) - lo
        is_white_paper = lo > policy.paper_luma_min and chroma < policy.paper_chroma_max
        is_tinted_paper = (
            lo >= policy.tinted_paper_luma_min
            and max(r, g, b) >= policy.tinted_paper_peak_min
            and chroma <= policy.tinted_paper_chroma_max
        )
        if is_white_paper or is_tinted_paper:
            paper_px += 1
    if (paper_px / n) >= policy.paper_ratio_min:
        return False
    confs = sorted(float(w.get("confidence", 0.0)) for w in words if str(w.get("text") or "").strip())
    if not confs:
        return True
    med_conf = confs[len(confs) // 2]
    strong_alpha = sum(
        1
        for w in words
        if float(w.get("confidence", 0.0)) >= 70.0 and sum(c.isalpha() for c in str(w.get("text") or "")) >= 3
    )
    if strong_alpha >= policy.photo_strong_alpha_override:
        return False
    return med_conf < policy.photo_med_conf_min or strong_alpha < policy.photo_strong_alpha_min


__all__ = ["is_non_document_photo"]
