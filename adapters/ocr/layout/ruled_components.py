"""Connected-component decomposition of intersecting CV/LSD ruled lines into distinct tables."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from typing import Any

from adapters.ocr.layout.cv_lsd import CV_MAX_COLS, CV_MAX_ROWS
from adapters.ocr.layout.milp_tiling import score_grid_edges, solve_rectangular_tiling


def cluster_1d(vals: Sequence[float], tol: float) -> list[int]:
    """Cluster 1D line coordinates within tolerance into integer axis positions."""
    if not vals:
        return []
    ordered = sorted(float(v) for v in vals)
    groups: list[list[float]] = [[ordered[0]]]
    for v in ordered[1:]:
        if v - groups[-1][-1] <= tol:
            groups[-1].append(v)
        else:
            groups.append([v])
    return [round(sum(g) / len(g)) for g in groups]


def is_outer_drawing_frame(xs: Sequence[int], ys: Sequence[int], width: int, height: int) -> bool:
    """Reject a degenerate 1x1 border rectangle framing a drawing or full page."""
    if len(xs) != 2 or len(ys) != 2:
        return False
    return (xs[1] - xs[0]) > width * 0.55 and (ys[1] - ys[0]) > height * 0.55


def ruled_component_tables(ev: Any, width: int, height: int, tokens: Sequence[Any]):
    """Split ev.segments into independent intersecting ruled table components (single CV pass)."""
    segs = list(ev.segments)
    if not segs:
        return []
    tol = max(6.0, max(width, height) * 0.004)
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
    # Discard standalone underlines/ticks with fewer than 2 orthogonal intersections.
    keep = {i for i, nbrs in hits.items() if len(nbrs) >= 2}
    if not keep:
        return []

    def _components(node_set: set[int]) -> list[list[int]]:
        parent = {i: i for i in node_set}

        def _find(a: int) -> int:
            while parent[a] != a:
                parent[a] = parent[parent[a]]
                a = parent[a]
            return a

        for i in node_set:
            for j in hits[i]:
                if j in node_set:
                    ra, rb = _find(i), _find(j)
                    if ra != rb:
                        parent[ra] = rb
        groups: dict[int, list[int]] = defaultdict(list)
        for i in node_set:
            groups[_find(i)].append(i)
        return list(groups.values())

    # Strip full-page outer drawing border when interior contains >= 2 disjoint components.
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
        inner = keep - outer
        inner_comps = [
            c
            for c in _components(inner)
            if sum(1 for i in c if segs[i].orientation == "H") >= 2
            and sum(1 for i in c if segs[i].orientation == "V") >= 2
        ]
        if len(inner_comps) >= 2:
            keep = inner

    comps = _components(keep)
    tables = []
    min_gap = max(8, round(max(width, height) * 0.004))
    for comp in comps:
        ch = [segs[i] for i in comp if segs[i].orientation == "H"]
        cv = [segs[i] for i in comp if segs[i].orientation == "V"]
        if len(ch) < 2 or len(cv) < 2:
            continue
        xs = cluster_1d([s.coord for s in cv], max(tol, min_gap))
        ys = cluster_1d([s.coord for s in ch], max(tol, min_gap))
        if len(xs) < 2 or len(ys) < 2 or len(xs) > CV_MAX_COLS or len(ys) > CV_MAX_ROWS:
            continue
        if is_outer_drawing_frame(xs, ys, width, height):
            continue
        n_rows, n_cols = len(ys) - 1, len(xs) - 1
        h_probs = [[0.0] * n_cols for _ in range(n_rows + 1)]
        v_probs = [[0.0] * (n_cols + 1) for _ in range(n_rows)]
        for s in ch:
            ri = min(range(len(ys)), key=lambda k: abs(ys[k] - s.coord))
            if abs(ys[ri] - s.coord) > tol * 2:
                continue
            for c in range(n_cols):
                span = max(1, xs[c + 1] - xs[c])
                if (min(s.x1, xs[c + 1]) - max(s.x0, xs[c])) / span >= 0.45:
                    h_probs[ri][c] = max(h_probs[ri][c], 0.95)
        for s in cv:
            ci = min(range(len(xs)), key=lambda k: abs(xs[k] - s.coord))
            if abs(xs[ci] - s.coord) > tol * 2:
                continue
            for r in range(n_rows):
                span = max(1, ys[r + 1] - ys[r])
                if (min(s.y1, ys[r + 1]) - max(s.y0, ys[r])) / span >= 0.45:
                    v_probs[r][ci] = max(v_probs[r][ci], 0.95)
        h_s, v_s = score_grid_edges([float(x) for x in xs], [float(y) for y in ys], cv_h_probs=h_probs, cv_v_probs=v_probs, tokens=tokens)
        tiling = solve_rectangular_tiling(h_s, v_s)
        if not tiling.rectangles:
            continue
        cells = [
            dict(rows=[r0, r1], columns=[c0, c1], readings={}, box=[xs[c0], ys[r0], xs[c1], ys[r1]])
            for r0, r1, c0, c1 in tiling.rectangles
        ]
        tables.append((xs, ys, cells, dict(vertical=v_probs, horizontal=h_probs, recovered=[], solver=f"comp_{tiling.backend}", degraded_grid=tiling.degraded_grid, branch_b=ev.branch_b_summary)))
    tables.sort(key=lambda t: (t[1][0], t[0][0]))
    return tables
