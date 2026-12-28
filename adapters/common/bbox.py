"""Shared bounding-box geometry, overlap metrics, and token projection helpers."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, TypeVar

_T = TypeVar("_T")


@dataclass(frozen=True)
class LineGroupingPolicy:
    """Two-pass policy grouping body tokens first, then attaching small operators/punctuation."""

    body_height_ratio: float = 0.55
    body_overlap_ratio: float = 0.45
    attach_pad_ratio: float = 0.15


_DEFAULT_LINE_GROUPING_POLICY = LineGroupingPolicy()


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


def _attach_small_items(
    small: Sequence[tuple[_T, tuple[float, float, float, float]]],
    lines: list[list[tuple[_T, tuple[float, float, float, float]]]],
    bounds: list[list[float]],
    policy: LineGroupingPolicy,
) -> None:
    for item, bb in small:
        cy = 0.5 * (bb[1] + bb[3])
        best_idx = -1
        best_dist = float("inf")
        for idx, (ly0, ly1) in enumerate(bounds):
            pad = max(1.0, (ly1 - ly0) * policy.attach_pad_ratio)
            if (ly0 - pad) <= cy <= (ly1 + pad):
                dist = abs(cy - 0.5 * (ly0 + ly1))
                if dist < best_dist:
                    best_dist = dist
                    best_idx = idx
        if best_idx >= 0:
            lines[best_idx].append((item, bb))
        else:
            lines.append([(item, bb)])
            bounds.append([bb[1], bb[3]])


def group_boxes_into_lines(
    items: Sequence[_T],
    box_fn: Callable[[_T], Sequence[float]],
    *,
    policy: LineGroupingPolicy = _DEFAULT_LINE_GROUPING_POLICY,
) -> list[list[_T]]:
    """Group items into reading-order lines without short operators splitting formula rows."""
    if not items:
        return []
    pairs = [(it, to_upright_bbox(box_fn(it))) for it in items]
    heights = sorted(max(1.0, bb[3] - bb[1]) for _, bb in pairs)
    h_med = heights[len(heights) // 2]
    body_min_h = h_med * policy.body_height_ratio
    body = sorted(
        (p for p in pairs if (p[1][3] - p[1][1]) >= body_min_h), key=lambda p: (0.5 * (p[1][1] + p[1][3]), p[1][0])
    )
    small = sorted(
        (p for p in pairs if (p[1][3] - p[1][1]) < body_min_h), key=lambda p: (0.5 * (p[1][1] + p[1][3]), p[1][0])
    )
    if not body:
        body, small = small, []

    lines: list[list[tuple[_T, tuple[float, float, float, float]]]] = []
    bounds: list[list[float]] = []
    for item, bb in body:
        placed = False
        for ln, bnd in zip(lines, bounds, strict=False):
            v_ov = min(bnd[1], bb[3]) - max(bnd[0], bb[1])
            min_h = max(1.0, min(bnd[1] - bnd[0], bb[3] - bb[1]))
            if v_ov >= policy.body_overlap_ratio * min_h:
                ln.append((item, bb))
                ys0 = sorted(p[1][1] for p in ln)
                ys1 = sorted(p[1][3] for p in ln)
                mid = len(ln) // 2
                bnd[0], bnd[1] = ys0[mid], ys1[mid]
                placed = True
                break
        if not placed:
            lines.append([(item, bb)])
            bounds.append([bb[1], bb[3]])

    _attach_small_items(small, lines, bounds, policy)
    order = sorted(range(len(lines)), key=lambda i: 0.5 * (bounds[i][0] + bounds[i][1]))
    result: list[list[_T]] = []
    for idx in order:
        ln = sorted(lines[idx], key=lambda p: p[1][0])
        result.append([it for it, _ in ln])
    return result


__all__ = [
    "LineGroupingPolicy",
    "box_ioa",
    "box_iou",
    "group_boxes_into_lines",
    "horiz_overlap_ratio",
    "poly_bbox_mpt",
    "to_upright_bbox",
    "tok_box",
    "tok_text",
    "token_cut_ratio",
    "union_bbox",
]
