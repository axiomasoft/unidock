"""Pure-Python 2D bounding-box and convex polygon IoU helpers for spatial IAA."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from adapters.common.alignment import box_iou

__all__ = ["geom_iou"]


def _to_bbox(geom: Any) -> tuple[float, float, float, float] | None:
    if geom is None:
        return None
    if isinstance(geom, Mapping):
        geom = geom.get("polygon_mpt") or geom.get("bbox")
    if not geom:
        return None
    if isinstance(geom[0], (int, float)) and len(geom) == 4:
        x0, y0, x1, y1 = (float(v) for v in geom)
        return (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
    xs = [float(p[0]) for p in geom]
    ys = [float(p[1]) for p in geom]
    return (min(xs), min(ys), max(xs), max(ys))


def _poly_area(poly: Sequence[tuple[float, float]]) -> float:
    n = len(poly)
    if n < 3:
        return 0.0
    s = 0.0
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        s += x1 * y2 - x2 * y1
    return abs(s) * 0.5


def _ensure_ccw(poly: Sequence[tuple[float, float]]) -> list[tuple[float, float]]:
    pts = [(float(p[0]), float(p[1])) for p in poly]
    signed = sum(
        pts[i][0] * pts[(i + 1) % len(pts)][1] - pts[(i + 1) % len(pts)][0] * pts[i][1] for i in range(len(pts))
    )
    return list(reversed(pts)) if signed < 0 else pts


def _line_intersect(
    s: tuple[float, float],
    e: tuple[float, float],
    a: tuple[float, float],
    b: tuple[float, float],
) -> tuple[float, float]:
    dc = (a[0] - b[0], a[1] - b[1])
    dp = (s[0] - e[0], s[1] - e[1])
    n1 = a[0] * b[1] - a[1] * b[0]
    n2 = s[0] * e[1] - s[1] * e[0]
    denom = dc[0] * dp[1] - dc[1] * dp[0]
    if abs(denom) < 1e-12:
        return e
    return ((n1 * dp[0] - n2 * dc[0]) / denom, (n1 * dp[1] - n2 * dc[1]) / denom)


def _sutherland_hodgman_clip(
    subject: Sequence[tuple[float, float]],
    clip: Sequence[tuple[float, float]],
) -> list[tuple[float, float]]:
    output = list(subject)
    cp = list(clip)
    for i in range(len(cp)):
        a = cp[i]
        b = cp[(i + 1) % len(cp)]
        inp = output
        output = []
        if not inp:
            break
        s = inp[-1]
        for e in inp:
            cross_e = (b[0] - a[0]) * (e[1] - a[1]) - (b[1] - a[1]) * (e[0] - a[0])
            cross_s = (b[0] - a[0]) * (s[1] - a[1]) - (b[1] - a[1]) * (s[0] - a[0])
            if cross_e >= 0:
                if cross_s < 0:
                    output.append(_line_intersect(s, e, a, b))
                output.append(e)
            elif cross_s >= 0:
                output.append(_line_intersect(s, e, a, b))
            s = e
    return output


def geom_iou(a: Any, b: Any) -> float:
    """Compute IoU between two axis-aligned boxes or convex/near-convex polygons."""
    is_poly_a = isinstance(a, Sequence) and a and isinstance(a[0], Sequence)
    is_poly_b = isinstance(b, Sequence) and b and isinstance(b[0], Sequence)
    if is_poly_a and is_poly_b:
        pa, pb = _ensure_ccw(a), _ensure_ccw(b)
        area_a, area_b = _poly_area(pa), _poly_area(pb)
        if area_a <= 0.0 or area_b <= 0.0:
            return 0.0
        clipped = _sutherland_hodgman_clip(pa, pb)
        inter = _poly_area(clipped)
        union = area_a + area_b - inter
        return max(0.0, min(1.0, inter / union)) if union > 0.0 else 0.0
    ba, bb = _to_bbox(a), _to_bbox(b)
    if ba is None or bb is None:
        return 0.0
    return box_iou(ba, bb)
