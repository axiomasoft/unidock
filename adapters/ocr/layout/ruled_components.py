"""Connected-component decomposition preserving clean CV/LSD axes (`ev.x_axes`, `ev.y_axes`)."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from typing import Any

from adapters.ocr.layout.cv_lsd import CV_MAX_COLS, CV_MAX_ROWS
from adapters.ocr.layout.milp_tiling import score_grid_edges, solve_rectangular_tiling
from adapters.ocr.layout.ruled_filters import (
    collapse_double_rule_rows,
    is_cad_drawing_region,
    prune_phantom_axes,
    split_stacked_tables,
    trim_table_edges,
)


def is_outer_drawing_frame(xs: Sequence[int], ys: Sequence[int], width: int, height: int) -> bool:
    """Reject a degenerate 1x1 border rectangle framing a drawing or full page."""
    if len(xs) != 2 or len(ys) != 2:
        return False
    return (xs[1] - xs[0]) > width * 0.55 and (ys[1] - ys[0]) > height * 0.55


def _tok_center(tok: Any) -> tuple[float, float]:
    b = tok.box if hasattr(tok, "box") else tok[1]
    return 0.5 * (float(b[0]) + float(b[2])), 0.5 * (float(b[1]) + float(b[3]))


def passes_table_quality_gate(
    rects: Sequence[tuple[int, int, int, int]],
    xs: Sequence[int],
    ys: Sequence[int],
    tokens: Sequence[Any],
    *,
    v_probs: Sequence[Sequence[float]] | None = None,
) -> bool:
    """Reject degenerate 1-cell tables, 1-row signature strips, and empty/phantom grids."""
    if len(rects) <= 1:
        return False
    if not tokens:
        if len(ys) == 2 and v_probs:
            row0 = v_probs[0]
            strong_inner = sum(1 for c in range(1, max(1, len(row0) - 1)) if float(row0[c]) >= 0.65)
            if strong_inner < 2:
                return False
        return True
    centers = [_tok_center(t) for t in tokens]
    pop_cells = 0
    for r0, r1, c0, c1 in rects:
        x0, y0, x1, y1 = xs[c0], ys[r0], xs[c1], ys[r1]
        if any(x0 <= cx <= x1 and y0 <= cy <= y1 for cx, cy in centers):
            pop_cells += 1
    if len(ys) == 2:
        if pop_cells < 3:
            return False
        if v_probs and v_probs[0]:
            row0 = v_probs[0]
            strong_inner = sum(1 for c in range(1, max(1, len(row0) - 1)) if float(row0[c]) >= 0.65)
            if strong_inner < 2:
                return False
    if pop_cells < 2:
        return False
    if len(rects) >= 12 and (pop_cells / len(rects)) < 0.12:
        return False
    return True


def _slice_probs(
    ev_probs: Sequence[Sequence[float]],
    r_indices: Sequence[int],
    c_indices: Sequence[int],
    *,
    is_h: bool,
) -> list[list[float]]:
    if not ev_probs:
        return []
    out: list[list[float]] = []
    if is_h:
        for ri in r_indices:
            row_p = ev_probs[ri] if ri < len(ev_probs) else ()
            out.append(
                [
                    max((float(row_p[c]) for c in range(c0, c1) if c < len(row_p)), default=0.0)
                    for c0, c1 in zip(c_indices, c_indices[1:])
                ]
            )
    else:
        for r0, r1 in zip(r_indices, r_indices[1:]):
            out.append(
                [
                    max(
                        (float(ev_probs[r][ci]) for r in range(r0, r1) if r < len(ev_probs) and ci < len(ev_probs[r])),
                        default=0.0,
                    )
                    for ci in c_indices
                ]
            )
    return out


def ruled_component_tables(ev: Any, width: int, height: int, tokens: Sequence[Any]):
    """Split ev.segments into independent tables while preserving clean ev.x_axes / ev.y_axes."""
    ev_xs = [round(x) for x in ev.x_axes]
    ev_ys = [round(y) for y in ev.y_axes]
    if len(ev_xs) < 2 or len(ev_ys) < 2:
        return []
    segs = list(ev.segments)
    if not segs:
        return []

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

    # Strip full-page outer drawing border when interior contains >= 2 disjoint ruled components.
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
    for comp in comps:
        ch = [segs[i] for i in comp if segs[i].orientation == "H"]
        cv = [segs[i] for i in comp if segs[i].orientation == "V"]
        if len(ch) < 2 or len(cv) < 2:
            continue
        cx0 = min(min(s.x0 for s in ch), min(s.x0 for s in cv))
        cx1 = max(max(s.x1 for s in ch), max(s.x1 for s in cv))
        cy0 = min(min(s.y0 for s in ch), min(s.y0 for s in cv))
        cy1 = max(max(s.y1 for s in ch), max(s.y1 for s in cv))
        # Always clip axes to the component's real bounds (even when len(comps) == 1).
        x_idx = [i for i, x in enumerate(ev_xs) if cx0 - tol <= x <= cx1 + tol]
        y_idx = [i for i, y in enumerate(ev_ys) if cy0 - tol <= y <= cy1 + tol]
        if len(x_idx) < 2 or len(y_idx) < 2 or len(x_idx) > CV_MAX_COLS or len(y_idx) > CV_MAX_ROWS:
            continue
        xs = [ev_xs[i] for i in x_idx]
        ys = [ev_ys[i] for i in y_idx]
        if is_outer_drawing_frame(xs, ys, width, height):
            continue
        h_probs = _slice_probs(ev.h_probs, y_idx, x_idx, is_h=True)
        v_probs = _slice_probs(ev.v_probs, y_idx, x_idx, is_h=False)
        for s_xs, s_ys, s_hp, s_vp in split_stacked_tables(xs, ys, h_probs, v_probs, segs, tol, tokens=tokens):
            t_xs, t_ys, t_hp, t_vp = trim_table_edges(s_xs, s_ys, s_hp, s_vp, tokens)
            if len(t_xs) < 2 or len(t_ys) < 2:
                continue
            p_xs, p_ys, p_hp, p_vp = prune_phantom_axes(t_xs, t_ys, t_hp, t_vp, tokens)
            p_xs, p_ys, p_hp, p_vp = collapse_double_rule_rows(p_xs, p_ys, p_hp, p_vp, tokens)
            if len(p_xs) < 2 or len(p_ys) < 2:
                continue
            if is_outer_drawing_frame(p_xs, p_ys, width, height):
                continue
            h_s, v_s = score_grid_edges([float(x) for x in p_xs], [float(y) for y in p_ys], cv_h_probs=p_hp, cv_v_probs=p_vp, tokens=tokens)
            tiling = solve_rectangular_tiling(h_s, v_s)
            if not passes_table_quality_gate(tiling.rectangles, p_xs, p_ys, tokens, v_probs=p_vp):
                continue
            if is_cad_drawing_region(ev.lines_bin, p_xs, p_ys, tiling.rectangles, tokens):
                continue
            cells = [dict(rows=[r0, r1], columns=[c0, c1], readings={}, box=[p_xs[c0], p_ys[r0], p_xs[c1], p_ys[r1]]) for r0, r1, c0, c1 in tiling.rectangles]
            solver_tag = tiling.backend if len(comps) == 1 else f"comp_{tiling.backend}"
            tables.append((p_xs, p_ys, cells, dict(vertical=p_vp, horizontal=p_hp, recovered=[], solver=solver_tag, degraded_grid=tiling.degraded_grid, branch_b=ev.branch_b_summary)))
    tables.sort(key=lambda t: (t[1][0], t[0][0]))
    return tables
