"""Chromatic seal box extraction and cursive-signature filtering."""

from __future__ import annotations

from collections.abc import Sequence

from adapters.common.cc import connected_components_mask
from adapters.ocr.contracts.page import SealCandidate
from adapters.ocr.geometry.config import SealPolicy

_DEFAULT_SEAL_POLICY = SealPolicy()


def merge_nearby_seals(boxes: Sequence[SealCandidate], pad: int, w: int, h: int) -> list[SealCandidate]:
    """Merge overlapping or near-adjacent seal fragments into consolidated boxes."""
    if len(boxes) <= 1:
        return list(boxes)
    merged = list(boxes)
    changed = True
    while changed:
        changed = False
        out: list[SealCandidate] = []
        used = [False] * len(merged)
        for i, a in enumerate(merged):
            if used[i]:
                continue
            x0, y0, x1, y1 = a.bbox
            pixels = a.chromatic_ratio * max(1, (x1 - x0) * (y1 - y0))
            conf = a.confidence
            used[i] = True
            for j in range(i + 1, len(merged)):
                if used[j]:
                    continue
                bx0, by0, bx1, by1 = merged[j].bbox
                if not (bx0 > x1 + pad or bx1 < x0 - pad or by0 > y1 + pad or by1 < y0 - pad):
                    x0, y0, x1, y1 = min(x0, bx0), min(y0, by0), max(x1, bx1), max(y1, by1)
                    pixels += merged[j].chromatic_ratio * max(1, (bx1 - bx0) * (by1 - by0))
                    conf = max(conf, merged[j].confidence)
                    used[j] = True
                    changed = True
            x0, y0, x1, y1 = max(0, x0), max(0, y0), min(w, x1), min(h, y1)
            cr = min(1.0, pixels / max(1, (x1 - x0) * (y1 - y0)))
            out.append(SealCandidate(bbox=(x0, y0, x1, y1), chromatic_ratio=cr, confidence=min(0.99, conf)))
        merged = out
    return merged


def is_cursive_signature_candidate(
    mask: bytes,
    w: int,
    bbox: tuple[int, int, int, int],
    *,
    policy: SealPolicy = _DEFAULT_SEAL_POLICY,
) -> bool:
    """Reject sparse blue handwritten cursive signatures by CC fragmentation vs real stamps."""
    x0, y0, x1, y1 = bbox
    bw, bh = max(1, x1 - x0), max(1, y1 - y0)
    sub = bytearray(bw * bh)
    for yy in range(bh):
        src = (y0 + yy) * w + x0
        sub[yy * bw : (yy + 1) * bw] = mask[src : src + bw]
    comps = [c.area for c in connected_components_mask(sub, bw, bh, connectivity=4, min_area=3)]
    if not comps:
        return True
    total = sum(comps) or 1
    small_glyphs = sum(1 for c in comps if 4 <= c <= 200)
    return small_glyphs < policy.signature_small_glyph_min or (max(comps) / total) > policy.signature_max_cc_frac


def extract_chromatic_seals(
    mask: bytes,
    w: int,
    h: int,
    *,
    policy: SealPolicy = _DEFAULT_SEAL_POLICY,
) -> tuple[SealCandidate, ...]:
    """Group chromatic mask pixels into candidate bounding boxes."""
    step = max(1, max(w, h) // 160)
    gw, gh = (w + step - 1) // step, (h + step - 1) // step
    try:
        import numpy as np

        arr = np.frombuffer(mask, dtype=np.uint8).reshape(h, w) != 0
        pad_h, pad_w = gh * step - h, gw * step - w
        if pad_h or pad_w:
            arr = np.pad(arr, ((0, pad_h), (0, pad_w)), mode="constant", constant_values=False)
        grid = arr.reshape(gh, step, gw, step).sum(axis=(1, 3)).ravel().tolist()
    except Exception:
        grid = [0] * (gw * gh)
        for y in range(h):
            row, gy = y * w, (y // step) * gw
            for x in range(w):
                if mask[row + x]:
                    grid[gy + x // step] += 1
    min_cell_hits = max(2, (step * step) // 16) if step >= 4 else 1
    min_pixels = max(12, int(w * h * policy.min_pixels_ratio))
    min_side = max(8, int(min(w, h) * policy.min_side_ratio))
    bin_grid = bytearray(1 if g >= min_cell_hits else 0 for g in grid)
    out: list[SealCandidate] = []
    for comp in connected_components_mask(bin_grid, gw, gh, connectivity=8, min_area=1, keep_pixels=True):
        total = sum(grid[cy * gw + cx] for cx, cy in comp.pixels)
        x0, y0 = comp.bbox[0] * step, comp.bbox[1] * step
        x1, y1 = min(w, comp.bbox[2] * step), min(h, comp.bbox[3] * step)
        bw, bh = x1 - x0, y1 - y0
        cr = min(1.0, total / max(1, bw * bh))
        if total >= min_pixels and bw >= min_side and bh >= min_side and cr >= policy.min_chromatic_ratio:
            conf = min(0.99, 0.55 + 0.45 * min(cr, 0.6) / 0.6)
            out.append(SealCandidate(bbox=(x0, y0, x1, y1), chromatic_ratio=cr, confidence=conf))
    return tuple(merge_nearby_seals(out, pad=max(4, step * 2), w=w, h=h))


__all__ = ["extract_chromatic_seals", "is_cursive_signature_candidate", "merge_nearby_seals"]
