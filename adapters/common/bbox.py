"""Shared bounding-box geometry, overlap metrics, and token projection helpers."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any


def tok_box(tok: Any) -> tuple[float, float, float, float]:
    """Extract `(x0, y0, x1, y1)` float tuple from a Token object or tuple record."""
    b = tok.box if hasattr(tok, "box") else tok[1]
    return float(b[0]), float(b[1]), float(b[2]), float(b[3])


def tok_text(tok: Any) -> str:
    """Extract string text from a Token object or tuple record."""
    return str(tok.text if hasattr(tok, "text") else tok[2])


def to_upright_bbox(box: Sequence[float]) -> tuple[float, float, float, float]:
    """Return canonical `(min_x, min_y, max_x, max_y)` float bbox."""
    x0, y0, x1, y1 = (float(v) for v in box)
    return (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))


def box_iou(a: Sequence[float], b: Sequence[float]) -> float:
    """Intersection over Union between two `[x0, y0, x1, y1]` boxes."""
    ix0, iy0 = max(float(a[0]), float(b[0])), max(float(a[1]), float(b[1]))
    ix1, iy1 = min(float(a[2]), float(b[2])), min(float(a[3]), float(b[3]))
    inter = max(0.0, ix1 - ix0) * max(0.0, iy1 - iy0)
    if inter <= 0.0:
        return 0.0
    aa = max(0.0, float(a[2]) - float(a[0])) * max(0.0, float(a[3]) - float(a[1]))
    ab = max(0.0, float(b[2]) - float(b[0])) * max(0.0, float(b[3]) - float(b[1]))
    denom = aa + ab - inter
    return inter / denom if denom > 0.0 else 0.0


def box_ioa(inner: Sequence[float], outer: Sequence[float]) -> float:
    """Intersection over Area of `inner` box."""
    ix0, iy0 = max(float(inner[0]), float(outer[0])), max(float(inner[1]), float(outer[1]))
    ix1, iy1 = min(float(inner[2]), float(outer[2])), min(float(inner[3]), float(outer[3]))
    inter = max(0.0, ix1 - ix0) * max(0.0, iy1 - iy0)
    area = max(0.0, float(inner[2]) - float(inner[0])) * max(0.0, float(inner[3]) - float(inner[1]))
    return inter / area if area > 0.0 else 0.0


def horiz_overlap_ratio(a: Sequence[float], b: Sequence[float]) -> float:
    """Horizontal overlap divided by the shorter horizontal span."""
    ov = max(0.0, min(float(a[2]), float(b[2])) - max(float(a[0]), float(b[0])))
    w_min = min(max(0.0, float(a[2]) - float(a[0])), max(0.0, float(b[2]) - float(b[0])))
    return ov / w_min if w_min > 0.0 else 0.0


def union_bbox(boxes: Sequence[Sequence[float]], fallback: Sequence[float]) -> list[float]:
    """Compute rounded union bbox of valid boxes, or copy `fallback` when empty."""
    valid = [b for b in boxes if len(b) == 4 and b[2] >= b[0] and b[3] >= b[1]]
    if not valid:
        return [float(v) for v in fallback]
    return [
        round(min(float(b[0]) for b in valid), 2),
        round(min(float(b[1]) for b in valid), 2),
        round(max(float(b[2]) for b in valid), 2),
        round(max(float(b[3]) for b in valid), 2),
    ]


def poly_bbox_mpt(
    poly: Sequence[Sequence[float]] | None,
    fallback: Sequence[float] = (0.0, 0.0, 100000.0, 20000.0),
) -> list[float]:
    """Compute axis-aligned bounding box of a polygon in mpt coordinates."""
    if not poly:
        return [float(v) for v in fallback]
    xs = [float(p[0]) for p in poly]
    ys = [float(p[1]) for p in poly]
    return [min(xs), min(ys), max(xs), max(ys)]


def token_cut_ratio(
    orient: str,
    pos: float,
    lo: float,
    hi: float,
    tokens: Sequence[Any],
    *,
    margin_frac: float = 0.15,
) -> float:
    """Fraction of line segment `[lo, hi]` at `pos` cutting across token interiors."""
    span = max(1.0, hi - lo)
    cut = 0.0
    for tok in tokens:
        x0, y0, x1, y1 = tok_box(tok)
        if orient == "H":
            if y0 + margin_frac * (y1 - y0) <= pos <= y1 - margin_frac * (y1 - y0):
                ov = min(x1, hi) - max(x0, lo)
                if ov > 0.0:
                    cut += ov
        elif x0 + margin_frac * (x1 - x0) <= pos <= x1 - margin_frac * (x1 - x0):
            ov = min(y1, hi) - max(y0, lo)
            if ov > 0.0:
                cut += ov
    return min(1.0, cut / span)


__all__ = [
    "box_ioa",
    "box_iou",
    "horiz_overlap_ratio",
    "poly_bbox_mpt",
    "to_upright_bbox",
    "tok_box",
    "tok_text",
    "token_cut_ratio",
    "union_bbox",
]
