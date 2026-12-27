"""HiGHS MILP and deterministic DCEL fallback solvers for rectangular grid tiling."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any


def _tiling_objective(h_int, v_int, h_scores, v_scores, gamma_cont: float) -> float:
    total = 0.0
    for r, row in enumerate(h_int):
        for c, val in enumerate(row):
            if val:
                total += h_scores[r][c] + (gamma_cont if c + 1 < len(row) and row[c + 1] else 0.0)
    for r, row in enumerate(v_int):
        for c, val in enumerate(row):
            if val:
                total += v_scores[r][c] + (gamma_cont if r + 1 < len(v_int) and v_int[r + 1][c] else 0.0)
    return total


def _rect_to_edges(rects: Sequence[tuple[int, int, int, int]], n_rows: int, n_cols: int):
    h_int = [[0] * n_cols for _ in range(max(0, n_rows - 1))]
    v_int = [[0] * max(0, n_cols - 1) for _ in range(n_rows)]
    for r0, r1, c0, c1 in rects:
        for c in range(c0, c1):
            if r0 > 0:
                h_int[r0 - 1][c] = 1
            if r1 < n_rows:
                h_int[r1 - 1][c] = 1
        for r in range(r0, r1):
            if c0 > 0:
                v_int[r][c0 - 1] = 1
            if c1 < n_cols:
                v_int[r][c1 - 1] = 1
    return h_int, v_int


def _full_edges(h_int, v_int, n_cols: int):
    return [[1] * n_cols] + [list(r) for r in h_int] + [[1] * n_cols], [[1, *r, 1] for r in v_int]


def extract_rectangles_from_edges(
    h_edges: Sequence[Sequence[int]],
    v_edges: Sequence[Sequence[int]],
) -> list[tuple[int, int, int, int]]:
    """Extract sorted `(r0, r1, c0, c1)` cells from full boundary matrices `h` (`R+1 x C`), `v` (`R x C+1`)."""
    n_rows, n_cols = len(v_edges), (len(h_edges[0]) if h_edges else 0)
    seen = [[False] * n_cols for _ in range(n_rows)]
    rects: list[tuple[int, int, int, int]] = []
    for r in range(n_rows):
        for c in range(n_cols):
            if seen[r][c]:
                continue
            stack, group, seen[r][c] = [(r, c)], [], True
            while stack:
                y, x = stack.pop()
                group.append((y, x))
                for cond, ny, nx in (
                    (not v_edges[y][x] and x > 0, y, x - 1),
                    (not v_edges[y][x + 1] and x + 1 < n_cols, y, x + 1),
                    (not h_edges[y][x] and y > 0, y - 1, x),
                    (not h_edges[y + 1][x] and y + 1 < n_rows, y + 1, x),
                ):
                    if cond and not seen[ny][nx]:
                        seen[ny][nx] = True
                        stack.append((ny, nx))
            rects.append(
                (
                    min(y for y, _ in group),
                    max(y for y, _ in group) + 1,
                    min(x for _, x in group),
                    max(x for _, x in group) + 1,
                )
            )
    rects.sort()
    return rects


def _repair_dcel_vertex(
    r: int,
    c: int,
    fv: Sequence[Sequence[int]],
    fh: Sequence[Sequence[int]],
    h_int: list[list[int]],
    v_int: list[list[int]],
    h_scores: Sequence[Sequence[float]],
    v_scores: Sequence[Sequence[float]],
) -> tuple[bool, int]:
    n_e, s_e, w_e, e_e = fv[r - 1][c], fv[r][c], fh[r][c - 1], fh[r][c]
    deg = n_e + s_e + w_e + e_e
    if deg == 1:
        if n_e or s_e:
            rr, cc = (r if n_e else r - 1), c - 1
            v_int[rr][cc] = 1
            return True, int(v_scores[rr][cc] < -0.5)
        rr, cc = r - 1, (c if w_e else c - 1)
        h_int[rr][cc] = 1
        return True, int(h_scores[rr][cc] < -0.5)
    if deg == 2 and n_e != s_e and w_e != e_e:
        cands = [
            item
            for flag, item in (
                (not n_e, ("v", r - 1, c - 1, v_scores[r - 1][c - 1])),
                (not s_e, ("v", r, c - 1, v_scores[r][c - 1])),
                (not w_e, ("h", r - 1, c - 1, h_scores[r - 1][c - 1])),
                (not e_e, ("h", r - 1, c, h_scores[r - 1][c])),
            )
            if flag
        ]
        cands.sort(key=lambda t: t[3], reverse=True)
        kind, rr, cc, best_s = cands[0]
        amb = int(best_s < -0.5 or (len(cands) > 1 and best_s - cands[1][3] < 0.15))
        (v_int if kind == "v" else h_int)[rr][cc] = 1
        return True, amb
    return False, 0


def _merge_rectangles_indexed(
    rects: Sequence[tuple[int, int, int, int]],
    h_scores: Sequence[Sequence[float]],
    v_scores: Sequence[Sequence[float]],
    gamma_cont: float,
) -> list[tuple[int, int, int, int]]:
    """O(1)-indexed neighbor lookup rectangle merge maximizing exact MILP objective."""
    by_rc = set(rects)
    by_left: dict[tuple[int, int, int], tuple[int, int, int, int]] = {(r[0], r[1], r[2]): r for r in rects}
    by_top: dict[tuple[int, int, int], tuple[int, int, int, int]] = {(r[2], r[3], r[0]): r for r in rects}

    def _drop(rect: tuple[int, int, int, int]) -> None:
        by_rc.discard(rect)
        by_left.pop((rect[0], rect[1], rect[2]), None)
        by_top.pop((rect[2], rect[3], rect[0]), None)

    def _add(rect: tuple[int, int, int, int]) -> None:
        by_rc.add(rect)
        by_left[(rect[0], rect[1], rect[2])] = rect
        by_top[(rect[2], rect[3], rect[0])] = rect

    merged_any = True
    while merged_any:
        merged_any = False
        for rect in sorted(by_rc):
            if rect not in by_rc:
                continue
            r0, r1, c0, c1 = rect
            right = by_left.get((r0, r1, c1))
            if right is not None:
                gain = -sum(v_scores[r][c1 - 1] for r in range(r0, r1)) - max(0, r1 - r0 - 1) * gamma_cont
                if gain > 0:
                    _drop(rect)
                    _drop(right)
                    _add((r0, r1, c0, right[3]))
                    merged_any = True
                    break
            below = by_top.get((c0, c1, r1))
            if below is not None:
                gain = -sum(h_scores[r1 - 1][c] for c in range(c0, c1)) - max(0, c1 - c0 - 1) * gamma_cont
                if gain > 0:
                    _drop(rect)
                    _drop(below)
                    _add((r0, below[1], c0, c1))
                    merged_any = True
                    break
    return sorted(by_rc)


def _solve_dcel_fallback(h_scores, v_scores, *, gamma_cont: float):
    """Deterministic valid rectangular tiling optimizing the exact MILP objective."""
    n_rows = len(v_scores) if v_scores else len(h_scores) + 1
    n_cols = len(h_scores[0]) if h_scores and h_scores[0] else (len(v_scores[0]) + 1 if v_scores and v_scores[0] else 1)
    h_int = [
        [1 if h_scores[r][c] + gamma_cont * 0.5 >= 0.0 else 0 for c in range(n_cols)]
        for r in range(max(0, n_rows - 1))
    ]
    v_int = [
        [1 if v_scores[r][c] + gamma_cont * 0.5 >= 0.0 else 0 for c in range(max(0, n_cols - 1))]
        for r in range(n_rows)
    ]

    changed = True
    ambiguous_repairs = 0
    while changed:
        changed = False
        fh, fv = _full_edges(h_int, v_int, n_cols)
        for r in range(1, n_rows):
            for c in range(1, n_cols):
                did_fix, amb = _repair_dcel_vertex(r, c, fv, fh, h_int, v_int, h_scores, v_scores)
                if did_fix:
                    changed = True
                    ambiguous_repairs += amb

    rects = extract_rectangles_from_edges(*_full_edges(h_int, v_int, n_cols))
    merged = _merge_rectangles_indexed(rects, h_scores, v_scores, gamma_cont)
    h_int, v_int = _rect_to_edges(merged, n_rows, n_cols)
    return h_int, v_int, _tiling_objective(h_int, v_int, h_scores, v_scores, gamma_cont), ambiguous_repairs


def _solve_highs_milp(highspy_mod: Any, h_scores, v_scores, *, gamma_cont: float, time_limit_s: float):
    n_rows = len(v_scores) if v_scores else len(h_scores) + 1
    n_cols = len(h_scores[0]) if h_scores and h_scores[0] else (len(v_scores[0]) + 1 if v_scores and v_scores[0] else 1)
    solver = highspy_mod.Highs()
    solver.setOptionValue("threads", 1)
    solver.setOptionValue("time_limit", float(time_limit_s))
    solver.setOptionValue("output_flag", False)

    h_var = {(r, c): solver.addBinary(name=f"h_{r}_{c}") for r in range(1, n_rows) for c in range(n_cols)}
    v_var = {(r, c): solver.addBinary(name=f"v_{r}_{c}") for r in range(n_rows) for c in range(1, n_cols)}
    obj_terms = [h_scores[r - 1][c] * var for (r, c), var in h_var.items()]
    obj_terms.extend(v_scores[r][c - 1] * var for (r, c), var in v_var.items())

    v_cons = 0
    for r in range(1, n_rows):
        for c in range(1, n_cols):
            n_e, s_e, w_e, e_e = v_var[(r - 1, c)], v_var[(r, c)], h_var[(r, c - 1)], h_var[(r, c)]
            for expr in (
                n_e - s_e - w_e <= 0,
                n_e - s_e - e_e <= 0,
                s_e - n_e - w_e <= 0,
                s_e - n_e - e_e <= 0,
                w_e - e_e - n_e <= 0,
                w_e - e_e - s_e <= 0,
                e_e - w_e - n_e <= 0,
                e_e - w_e - s_e <= 0,
            ):
                solver.addConstr(expr)
                v_cons += 1

    m_cons = 0
    for r in range(1, n_rows):
        for c in range(n_cols - 1):
            z = solver.addVariable(lb=0.0, ub=1.0, name=f"zh_{r}_{c}")
            e1, e2 = h_var[(r, c)], h_var[(r, c + 1)]
            solver.addConstr(z <= e1)
            solver.addConstr(z <= e2)
            solver.addConstr(z >= e1 + e2 - 1)
            obj_terms.append(gamma_cont * z)
            m_cons += 3
    for r in range(n_rows - 1):
        for c in range(1, n_cols):
            z = solver.addVariable(lb=0.0, ub=1.0, name=f"zv_{r}_{c}")
            e1, e2 = v_var[(r, c)], v_var[(r + 1, c)]
            solver.addConstr(z <= e1)
            solver.addConstr(z <= e2)
            solver.addConstr(z >= e1 + e2 - 1)
            obj_terms.append(gamma_cont * z)
            m_cons += 3

    if not obj_terms:
        return [[] for _ in range(max(0, n_rows - 1))], [[] for _ in range(n_rows)], 0.0, v_cons, m_cons

    solver.maximize(sum(obj_terms[1:], obj_terms[0]))
    if "Optimal" not in str(solver.getModelStatus()):
        return None
    sol = solver.getSolution()

    def _val(var: Any) -> float:
        if hasattr(solver, "val"):
            return float(solver.val(var))
        return float(sol.get(var, 0.0)) if isinstance(sol, dict) else 0.0

    h_int = [[1 if _val(h_var[(r, c)]) >= 0.5 else 0 for c in range(n_cols)] for r in range(1, n_rows)]
    v_int = [[1 if _val(v_var[(r, c)]) >= 0.5 else 0 for c in range(1, n_cols)] for r in range(n_rows)]
    return h_int, v_int, _tiling_objective(h_int, v_int, h_scores, v_scores, gamma_cont), v_cons, m_cons
