"""Priority axis fusion (`vec->cv->tsr->ws`), log-odds edge scoring, and HiGHS MILP / DCEL tiling."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import math
import time
from typing import Any

from adapters.ocr.layout.cv_lsd import extract_edge_features

AXIS_MIN_SPACING_PT = 4.0
NARROW_COL_MIN_PX = 12.0
NARROW_COL_MIN_FRACTION = 0.15
TOKEN_SLICE_REJECT_RATIO = 0.20
DEFAULT_TIME_LIMIT_S = 1.5
DEFAULT_GAMMA_CONT = 0.8


@dataclass(frozen=True)
class FusionWeights:
    w_vec: float = 4.5
    w_cv: float = 2.6
    w_tsr: float = 2.2
    w_ws: float = 1.6
    bias: float = -1.2
    beta_tok: float = 7.0
    gamma_cont: float = DEFAULT_GAMMA_CONT
    edge_weights: tuple[float, ...] | None = None
    edge_bias: float = 0.0


@dataclass(frozen=True)
class TilingResult:
    h_edges: tuple[tuple[int, ...], ...]
    v_edges: tuple[tuple[int, ...], ...]
    rectangles: tuple[tuple[int, int, int, int], ...]
    backend: str  # "highs" | "dcel_fallback"
    degraded_grid: bool
    time_ms: float
    time_limit_s: float
    threads: int
    objective: float
    vertex_constraints: int
    mccormick_constraints: int


def _tok_box(tok: Any) -> tuple[float, float, float, float]:
    b = tok.box if hasattr(tok, "box") else tok[1]
    return float(b[0]), float(b[1]), float(b[2]), float(b[3])


def _slices_too_many_tokens(pos: float, axis_kind: str, tokens: Sequence[Any], reject_ratio: float = TOKEN_SLICE_REJECT_RATIO) -> bool:
    if not tokens:
        return False
    crossing = sliced = 0
    for t in tokens:
        x0, y0, x1, y1 = _tok_box(t)
        lo, hi = (x0, x1) if axis_kind == "x" else (y0, y1)
        span = hi - lo
        if span > 0 and lo <= pos <= hi:
            crossing += 1
            if (lo + 0.2 * span) <= pos <= (lo + 0.8 * span):
                sliced += 1
    return crossing > 0 and (sliced / crossing) > reject_ratio


def _has_protected_narrow_column(a: float, b: float, tokens: Sequence[Any], n_rows: int) -> bool:
    lo, hi = (a, b) if a <= b else (b, a)
    if hi - lo < NARROW_COL_MIN_PX:
        return False
    threshold = max(2, math.floor(NARROW_COL_MIN_FRACTION * max(1, n_rows)))
    count = 0
    for t in tokens:
        x0, _, x1, _ = _tok_box(t)
        if lo < 0.5 * (x0 + x1) < hi:
            count += 1
            if count >= threshold:
                return True
    return False


def fuse_axes(
    vec_axes: Sequence[float],
    cv_axes: Sequence[float],
    tsr_axes: Sequence[float],
    ws_axes: Sequence[float],
    *,
    axis_kind: str,
    tokens: Sequence[Any] = (),
    dpi: int = 300,
    n_rows: int = 1,
) -> list[float]:
    """Merge axes in strict priority `vec(1.5pt) -> cv(3px) -> tsr(6px) -> ws(8px)`."""
    min_spacing_px = AXIS_MIN_SPACING_PT * (dpi / 72.0)
    tiers = (
        ("vec", vec_axes, 1.5 * (dpi / 72.0)),
        ("cv", cv_axes, 3.0),
        ("tsr", tsr_axes, 6.0),
        ("ws", ws_axes, 8.0),
    )
    accepted: list[float] = []
    for name, candidates, tol in tiers:
        for raw in sorted(float(v) for v in candidates):
            if name in ("tsr", "ws") and _slices_too_many_tokens(raw, axis_kind, tokens):
                continue
            if not accepted:
                accepted.append(raw)
                continue
            nearest = min(accepted, key=lambda a: abs(a - raw))
            dist = abs(raw - nearest)
            if dist <= tol or dist < min_spacing_px:
                if axis_kind == "x" and _has_protected_narrow_column(nearest, raw, tokens, n_rows):
                    accepted.append(raw)
                continue
            accepted.append(raw)
    accepted.sort()
    out: list[float] = []
    for v in accepted:
        if not out or (v - out[-1]) >= min_spacing_px - 1e-6:
            out.append(v)
    return out


def _edge_token_cut_fraction(orient: str, pos: float, lo: float, hi: float, tokens: Sequence[Any]) -> float:
    span = max(1.0, hi - lo)
    overlap = 0.0
    for t in tokens:
        x0, y0, x1, y1 = _tok_box(t)
        if orient == "H":
            h = y1 - y0
            if (y0 + 0.15 * h) <= pos <= (y1 - 0.15 * h):
                overlap += max(0.0, min(x1, hi) - max(x0, lo))
        else:
            w = x1 - x0
            if (x0 + 0.15 * w) <= pos <= (x1 - 0.15 * w):
                overlap += max(0.0, min(y1, hi) - max(y0, lo))
    return min(1.0, overlap / span)


def _lookup(grid: Sequence[Sequence[float]] | None, r: int, c: int) -> float:
    if not grid or r < 0 or r >= len(grid) or not grid[r] or c < 0 or c >= len(grid[r]):
        return 0.0
    return float(grid[r][c])


def score_grid_edges(
    x_axes: Sequence[float],
    y_axes: Sequence[float],
    *,
    vec_h_probs: Sequence[Sequence[float]] | None = None,
    vec_v_probs: Sequence[Sequence[float]] | None = None,
    vec_observed: bool = False,
    cv_h_probs: Sequence[Sequence[float]] | None = None,
    cv_v_probs: Sequence[Sequence[float]] | None = None,
    tsr_h_probs: Sequence[Sequence[float]] | None = None,
    tsr_v_probs: Sequence[Sequence[float]] | None = None,
    ws_h_probs: Sequence[Sequence[float]] | None = None,
    ws_v_probs: Sequence[Sequence[float]] | None = None,
    tokens: Sequence[Any] = (),
    weights: FusionWeights = FusionWeights(),
) -> tuple[list[list[float]], list[list[float]]]:
    """Compute log-odds edge weights for internal H (`R-1 x C`) and V (`R x C-1`) edges."""
    n_rows, n_cols = len(y_axes) - 1, len(x_axes) - 1
    beta = max(6.0, min(8.0, weights.beta_tok))
    has_cv = bool(cv_h_probs or cv_v_probs)
    has_tsr = bool(tsr_h_probs or tsr_v_probs)
    has_ws = bool(ws_h_probs or ws_v_probs)

    def _score(orient: str, pos: float, lo: float, hi: float, pv: float, pc: float, pt: float, pw: float) -> float:
        tok_cut = _edge_token_cut_fraction(orient, pos, lo, hi, tokens)
        if weights.edge_weights is not None and len(weights.edge_weights) == 14:
            cont = max(pv if vec_observed else 0.0, pc)
            feats = extract_edge_features({
                "p_vec": pv, "vec_observed": vec_observed, "p_cv": pc, "p_tsr": pt, "p_ws": pw,
                "ink_density": pc, "continuity_ratio": cont, "token_cut_ratio": tok_cut,
                "gap_ratio": max(0.0, 1.0 - cont),
            })
            return weights.edge_bias + sum(w * f for w, f in zip(weights.edge_weights, feats)) - beta * tok_cut
        cv_only = has_cv and not vec_observed and not has_tsr and not has_ws
        w_sum = -0.35 if cv_only else weights.bias
        if vec_observed:
            w_sum += weights.w_vec * (pv - 0.35)
        if has_cv:
            w_sum += weights.w_cv * (pc - 0.35)
        if has_tsr:
            w_sum += weights.w_tsr * (pt - 0.35)
        if has_ws:
            w_sum += weights.w_ws * (pw - 0.35)
        tok_pen = min(beta * tok_cut, 0.45) if (cv_only and pc >= 0.65) else (beta * tok_cut)
        return w_sum - tok_pen

    h_scores = [
        [
            _score("H", y_axes[r], x_axes[c], x_axes[c + 1],
                   _lookup(vec_h_probs, r, c), _lookup(cv_h_probs, r, c),
                   _lookup(tsr_h_probs, r, c), _lookup(ws_h_probs, r, c))
            for c in range(n_cols)
        ]
        for r in range(1, n_rows)
    ]
    v_scores = [
        [
            _score("V", x_axes[c], y_axes[r], y_axes[r + 1],
                   _lookup(vec_v_probs, r, c), _lookup(cv_v_probs, r, c),
                   _lookup(tsr_v_probs, r, c), _lookup(ws_v_probs, r, c))
            for c in range(1, n_cols)
        ]
        for r in range(n_rows)
    ]
    return h_scores, v_scores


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


def _solve_dcel_fallback(h_scores, v_scores, *, gamma_cont: float):
    """Deterministic valid rectangular tiling optimizing the exact MILP objective."""
    n_rows = len(v_scores) if v_scores else len(h_scores) + 1
    n_cols = len(h_scores[0]) if h_scores and h_scores[0] else (len(v_scores[0]) + 1 if v_scores and v_scores[0] else 1)
    h_int = [[1 if h_scores[r][c] + gamma_cont * 0.5 >= 0.0 else 0 for c in range(n_cols)] for r in range(max(0, n_rows - 1))]
    v_int = [[1 if v_scores[r][c] + gamma_cont * 0.5 >= 0.0 else 0 for c in range(max(0, n_cols - 1))] for r in range(n_rows)]

    changed = True
    ambiguous_repairs = 0
    while changed:
        changed = False
        fh, fv = _full_edges(h_int, v_int, n_cols)
        for r in range(1, n_rows):
            for c in range(1, n_cols):
                n_e, s_e, w_e, e_e = fv[r - 1][c], fv[r][c], fh[r][c - 1], fh[r][c]
                deg = n_e + s_e + w_e + e_e
                if deg == 0:
                    continue
                if deg == 1:
                    if n_e or s_e:
                        rr, cc = (r if n_e else r - 1), c - 1
                        if v_scores[rr][cc] < -0.5:
                            ambiguous_repairs += 1
                        v_int[rr][cc] = 1
                    else:
                        rr, cc = r - 1, (c if w_e else c - 1)
                        if h_scores[rr][cc] < -0.5:
                            ambiguous_repairs += 1
                        h_int[rr][cc] = 1
                    changed = True
                elif deg == 2 and n_e != s_e and w_e != e_e:
                    cands = []
                    if not n_e:
                        cands.append(("v", r - 1, c - 1, v_scores[r - 1][c - 1]))
                    if not s_e:
                        cands.append(("v", r, c - 1, v_scores[r][c - 1]))
                    if not w_e:
                        cands.append(("h", r - 1, c - 1, h_scores[r - 1][c - 1]))
                    if not e_e:
                        cands.append(("h", r - 1, c, h_scores[r - 1][c]))
                    cands.sort(key=lambda t: t[3], reverse=True)
                    kind, rr, cc, best_s = cands[0]
                    if best_s < -0.5 or (len(cands) > 1 and best_s - cands[1][3] < 0.15):
                        ambiguous_repairs += 1
                    (v_int if kind == "v" else h_int)[rr][cc] = 1
                    changed = True

    rects = extract_rectangles_from_edges(*_full_edges(h_int, v_int, n_cols))
    by_rc = set(rects)
    merged_any = True
    while merged_any:
        merged_any = False
        for rect in sorted(by_rc):
            if rect not in by_rc:
                continue
            r0, r1, c0, c1 = rect
            right = next((q for q in by_rc if q[0] == r0 and q[1] == r1 and q[2] == c1), None)
            if right is not None:
                gain = -sum(v_scores[r][c1 - 1] for r in range(r0, r1)) - max(0, r1 - r0 - 1) * gamma_cont
                if gain > 0:
                    by_rc.difference_update((rect, right))
                    by_rc.add((r0, r1, c0, right[3]))
                    merged_any = True
                    break
            below = next((q for q in by_rc if q[2] == c0 and q[3] == c1 and q[0] == r1), None)
            if below is not None:
                gain = -sum(h_scores[r1 - 1][c] for c in range(c0, c1)) - max(0, c1 - c0 - 1) * gamma_cont
                if gain > 0:
                    by_rc.difference_update((rect, below))
                    by_rc.add((r0, below[1], c0, c1))
                    merged_any = True
                    break
    h_int, v_int = _rect_to_edges(sorted(by_rc), n_rows, n_cols)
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

    # 8 linear inequalities per internal vertex (N, S, W, E).
    v_cons = 0
    for r in range(1, n_rows):
        for c in range(1, n_cols):
            n_e, s_e, w_e, e_e = v_var[(r - 1, c)], v_var[(r, c)], h_var[(r, c - 1)], h_var[(r, c)]
            for expr in (
                n_e - s_e - w_e <= 0, n_e - s_e - e_e <= 0,
                s_e - n_e - w_e <= 0, s_e - n_e - e_e <= 0,
                w_e - e_e - n_e <= 0, w_e - e_e - s_e <= 0,
                e_e - w_e - n_e <= 0, e_e - w_e - s_e <= 0,
            ):
                solver.addConstr(expr)
                v_cons += 1

    # McCormick linearization for collinear edge continuation.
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


def solve_rectangular_tiling(
    h_scores: Sequence[Sequence[float]],
    v_scores: Sequence[Sequence[float]],
    *,
    gamma_cont: float = DEFAULT_GAMMA_CONT,
    time_limit_s: float = DEFAULT_TIME_LIMIT_S,
    highspy_module: Any | None = None,
    force_timeout: bool = False,
) -> TilingResult:
    """Solve global rectangular tiling via `HiGHS MILP` (1 thread, 1.5s cap) with DCEL fallback."""
    t0 = time.perf_counter()
    gamma = max(0.6, min(1.0, gamma_cont))
    n_rows = len(v_scores) if v_scores else len(h_scores) + 1
    n_cols = len(h_scores[0]) if h_scores and h_scores[0] else (len(v_scores[0]) + 1 if v_scores and v_scores[0] else 1)
    vc_exp = 8 * max(0, n_rows - 1) * max(0, n_cols - 1)
    mc_exp = 6 * max(0, n_rows - 1) * max(0, n_cols - 1)

    mod = highspy_module
    if mod is None and not force_timeout:
        try:
            import highspy  # type: ignore[import-not-found]
            mod = highspy
        except Exception:
            mod = None

    highs_failed = False
    if mod is not None and not force_timeout:
        res = _solve_highs_milp(mod, h_scores, v_scores, gamma_cont=gamma, time_limit_s=time_limit_s)
        if res is not None:
            h_int, v_int, obj, vc, mc = res
            fh, fv = _full_edges(h_int, v_int, n_cols)
            return TilingResult(
                tuple(tuple(r) for r in fh), tuple(tuple(r) for r in fv),
                tuple(extract_rectangles_from_edges(fh, fv)), "highs", False,
                (time.perf_counter() - t0) * 1000.0, time_limit_s, 1, obj, vc, mc,
            )
        highs_failed = True

    h_int, v_int, obj, amb_repairs = _solve_dcel_fallback(h_scores, v_scores, gamma_cont=gamma)
    fh, fv = _full_edges(h_int, v_int, n_cols)
    rects = extract_rectangles_from_edges(fh, fv)
    is_degraded = bool(force_timeout or highs_failed or amb_repairs > 0 or not rects)
    return TilingResult(
        tuple(tuple(r) for r in fh), tuple(tuple(r) for r in fv),
        tuple(rects), "dcel_fallback", is_degraded,
        (time.perf_counter() - t0) * 1000.0, time_limit_s, 1, obj, vc_exp, mc_exp,
    )


def extract_rectangles_from_edges(h_edges: Sequence[Sequence[int]], v_edges: Sequence[Sequence[int]]) -> list[tuple[int, int, int, int]]:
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
            rects.append((min(y for y, _ in group), max(y for y, _ in group) + 1,
                          min(x for _, x in group), max(x for _, x in group) + 1))
    rects.sort()
    return rects
