"""Outer drawing-frame rejection and full-page border stripping helpers."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from typing import Any


def is_outer_drawing_frame(xs: Sequence[int], ys: Sequence[int], width: int, height: int) -> bool:
    """Reject a degenerate 1x1 border rectangle framing a drawing or full page."""
    if len(xs) != 2 or len(ys) != 2:
        return False
    return (xs[1] - xs[0]) > width * 0.55 and (ys[1] - ys[0]) > height * 0.55


def build_connected_components(
    segs: Sequence[Any],
    width: int,
    height: int,
) -> tuple[list[list[int]], float]:
    """Build H/V intersection components stripping a full-page outer frame if >=2 tables lie inside."""
    tol = max(8.0, max(width, height) * 0.006)
    h_idx = [i for i, s in enumerate(segs) if s.orientation == "H"]
    v_idx = [i for i, s in enumerate(segs) if s.orientation == "V"]
    hits: dict[int, list[int]] = defaultdict(list)
    for hi in h_idx:
        hs = segs[hi]
        for vi in v_idx:
            vs = segs[vi]
            if (hs.x0 - tol <= vs.x0 <= hs.x1 + tol) and (vs.y0 - tol <= hs.y0 <= vs.y1 + tol):
                hits[hi].append(vi)
                hits[vi].append(hi)
    keep = {i for i, nbrs in hits.items() if len(nbrs) >= 2}
    if not keep:
        return [], tol

    def _find_groups(nodes: set[int]) -> list[list[int]]:
        parent = {i: i for i in nodes}
        for i in nodes:
            for j in hits[i]:
                if j in nodes:
                    ra, rb = i, j
                    while parent[ra] != ra:
                        ra = parent[ra]
                    while parent[rb] != rb:
                        rb = parent[rb]
                    if ra != rb:
                        parent[ra] = rb
        groups: dict[int, list[int]] = defaultdict(list)
        for i in nodes:
            r = i
            while parent[r] != r:
                r = parent[r]
            groups[r].append(i)
        return list(groups.values())

    outer = {
        i
        for i in keep
        if (
            segs[i].orientation == "H"
            and (segs[i].x1 - segs[i].x0) > 0.90 * width
            and (segs[i].y0 < 0.06 * height or segs[i].y0 > 0.94 * height)
        )
        or (
            segs[i].orientation == "V"
            and (segs[i].y1 - segs[i].y0) > 0.90 * height
            and (segs[i].x0 < 0.06 * width or segs[i].x0 > 0.94 * width)
        )
    }
    if outer:
        inner_comps = [
            c
            for c in _find_groups(keep - outer)
            if sum(1 for i in c if segs[i].orientation == "H") >= 2
            and sum(1 for i in c if segs[i].orientation == "V") >= 2
        ]
        if len(inner_comps) >= 2:
            keep = keep - outer
    return _find_groups(keep), tol


__all__ = ["build_connected_components", "is_outer_drawing_frame"]
