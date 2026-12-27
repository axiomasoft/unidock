"""Solvers for page precedence recovery: HodgeRank, O(N^2) MWFAS LR-Reach-Rank, and Open-Path MILP."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

DEFAULT_KAPPA_MAX = 0.25
DEFAULT_MILP_MAX_NODES = 40


@dataclass(frozen=True)
class HodgeRankResult:
    scores: dict[int, float]
    kappa_cyc: float
    order_conflict: bool


def _solve_linear_system(mat: list[list[float]], rhs: list[float]) -> list[float]:
    n = len(rhs)
    aug = [row[:] + [rhs[i]] for i, row in enumerate(mat)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(aug[r][col]))
        if abs(aug[pivot][col]) < 1e-12:
            continue
        aug[col], aug[pivot] = aug[pivot], aug[col]
        div = aug[col][col]
        for j in range(col, n + 1):
            aug[col][j] /= div
        for r in range(n):
            if r == col:
                continue
            factor = aug[r][col]
            if factor != 0.0:
                for j in range(col, n + 1):
                    aug[r][j] -= factor * aug[col][j]
    return [aug[i][n] for i in range(n)]


def compute_hodgerank(
    nodes: Sequence[int],
    edges: Mapping[tuple[int, int], float],
    *,
    kappa_threshold: float = DEFAULT_KAPPA_MAX,
) -> HodgeRankResult:
    """Cardinal HodgeRank on skew-symmetric flow `Y_ij = w(i->j) - w(j->i)` with cycle ratio `kappa_cyc`."""
    n = len(nodes)
    if n <= 1 or not edges:
        return HodgeRankResult({u: 0.0 for u in nodes}, 0.0, False)
    idx = {u: i for i, u in enumerate(nodes)}
    pairs: list[tuple[int, int, float, float]] = []
    seen: set[tuple[int, int]] = set()
    for (u, v) in edges:
        if u not in idx or v not in idx or u == v:
            continue
        i, j = idx[u], idx[v]
        key = (i, j) if i < j else (j, i)
        if key in seen:
            continue
        seen.add(key)
        wij = float(edges.get((nodes[key[0]], nodes[key[1]]), 0.0))
        wji = float(edges.get((nodes[key[1]], nodes[key[0]]), 0.0))
        cap = wij + wji
        if cap > 0.0:
            pairs.append((key[0], key[1], cap, (wij - wji) / cap))
    if not pairs:
        return HodgeRankResult({u: 0.0 for u in nodes}, 0.0, False)

    lap = [[0.0] * n for _ in range(n)]
    rhs = [0.0] * n
    for i, j, cap, yij in pairs:
        lap[i][i] += cap
        lap[j][j] += cap
        lap[i][j] -= cap
        lap[j][i] -= cap
        rhs[j] += cap * yij
        rhs[i] -= cap * yij

    if n <= 60:
        sub_mat = [lap[r][1:] for r in range(1, n)]
        sol = [0.0] + _solve_linear_system(sub_mat, rhs[1:])
    else:
        sol = [0.0] * n
        for _ in range(120):
            nxt = sol[:]
            for r in range(1, n):
                diag = lap[r][r]
                if diag <= 1e-12:
                    continue
                acc = rhs[r] - sum(lap[r][c] * sol[c] for c in range(n) if c != r)
                nxt[r] = 0.5 * sol[r] + 0.5 * (acc / diag)
            sol = nxt

    num = sum(cap * (yij - (sol[j] - sol[i])) ** 2 for i, j, cap, yij in pairs)
    den = sum(cap * (yij ** 2) for _, _, cap, yij in pairs)
    kappa = (num / den) if den > 1e-12 else 0.0
    return HodgeRankResult(
        scores={nodes[i]: sol[i] for i in range(n)},
        kappa_cyc=round(max(0.0, min(1.0, kappa)), 6),
        order_conflict=(kappa > kappa_threshold),
    )


def solve_mwfas_lr_reach_rank(
    nodes: Sequence[int],
    edges: Mapping[tuple[int, int], float],
) -> tuple[list[int], list[tuple[int, int]]]:
    """O(N^2) LR-Reach-Rank Minimum Weight Feedback Arc Set via incremental in/out degree sums."""
    remaining = set(nodes)
    out_adj: dict[int, list[tuple[int, float]]] = {u: [] for u in remaining}
    in_adj: dict[int, list[tuple[int, float]]] = {u: [] for u in remaining}
    out_deg: dict[int, int] = {u: 0 for u in remaining}
    in_deg: dict[int, int] = {u: 0 for u in remaining}
    out_w: dict[int, float] = {u: 0.0 for u in remaining}
    in_w: dict[int, float] = {u: 0.0 for u in remaining}

    for (u, v), w in edges.items():
        if u in remaining and v in remaining and u != v:
            wf = float(w)
            out_adj[u].append((v, wf))
            in_adj[v].append((u, wf))
            out_deg[u] += 1
            in_deg[v] += 1
            out_w[u] += wf
            in_w[v] += wf

    sinks: set[int] = {u for u in remaining if out_deg[u] == 0}
    sources: set[int] = {u for u in remaining if in_deg[u] == 0}
    left: list[int] = []
    right: list[int] = []

    def _remove(u: int) -> None:
        remaining.remove(u)
        sinks.discard(u)
        sources.discard(u)
        for v, wf in out_adj[u]:
            if v in remaining:
                in_deg[v] -= 1
                in_w[v] -= wf
                if in_deg[v] == 0:
                    sources.add(v)
        for v, wf in in_adj[u]:
            if v in remaining:
                out_deg[v] -= 1
                out_w[v] -= wf
                if out_deg[v] == 0:
                    sinks.add(v)

    while remaining:
        if sinks:
            u = min(sinks)
            right.append(u)
            _remove(u)
            continue
        if sources:
            u = min(sources)
            left.append(u)
            _remove(u)
            continue
        best = max(remaining, key=lambda u: (out_w[u] - in_w[u], -u))
        left.append(best)
        _remove(best)

    order = left + list(reversed(right))
    pos = {u: i for i, u in enumerate(order)}
    removed = sorted((u, v) for (u, v), w in edges.items() if w > 0 and u in pos and v in pos and pos[u] > pos[v])
    return order, removed


def _solve_open_path_dp(nodes: Sequence[int], edges: Mapping[tuple[int, int], float]) -> list[int]:
    n = len(nodes)
    idx = {u: i for i, u in enumerate(nodes)}
    w = [[0.0] * n for _ in range(n)]
    for (u, v), val in edges.items():
        if u in idx and v in idx and u != v:
            w[idx[u]][idx[v]] = float(val)
    full = (1 << n) - 1
    dp: dict[tuple[int, int], float] = {(1 << i, i): 0.0 for i in range(n)}
    parent: dict[tuple[int, int], int] = {}
    for mask in range(1, full + 1):
        for last in range(n):
            val = dp.get((mask, last))
            if val is None:
                continue
            for nxt in range(n):
                if mask & (1 << nxt):
                    continue
                nmask = mask | (1 << nxt)
                cand = val + w[last][nxt]
                key = (nmask, nxt)
                if key not in dp or cand > dp[key]:
                    dp[key] = cand
                    parent[key] = last
    best_last = max(range(n), key=lambda i: (dp.get((full, i), -1.0), -nodes[i]))
    path: list[int] = []
    cur_mask, cur = full, best_last
    while cur_mask:
        path.append(nodes[cur])
        prev = parent.get((cur_mask, cur))
        cur_mask ^= 1 << cur
        if prev is None:
            break
        cur = prev
    path.reverse()
    return path


def _refine_open_path_2opt(order: list[int], edges: Mapping[tuple[int, int], float]) -> list[int]:
    """Adjacent 2-opt refinement accounting for full (prev, a), (a, b), (b, next) edge delta."""
    n = len(order)
    if n < 2:
        return order
    max_passes = max(4, n * n)
    for _ in range(max_passes):
        improved = False
        for i in range(n - 1):
            a, b = order[i], order[i + 1]
            prev_n = order[i - 1] if i > 0 else None
            next_n = order[i + 2] if i + 2 < n else None
            cur_w = (
                (float(edges.get((prev_n, a), 0.0)) if prev_n is not None else 0.0)
                + float(edges.get((a, b), 0.0))
                + (float(edges.get((b, next_n), 0.0)) if next_n is not None else 0.0)
            )
            swap_w = (
                (float(edges.get((prev_n, b), 0.0)) if prev_n is not None else 0.0)
                + float(edges.get((b, a), 0.0))
                + (float(edges.get((a, next_n), 0.0)) if next_n is not None else 0.0)
            )
            if swap_w > cur_w + 1e-9:
                order[i], order[i + 1] = b, a
                improved = True
        if not improved:
            break
    return order


def _solve_highs_open_path(
    mod: Any, ordered_nodes: list[int], edges: Mapping[tuple[int, int], float], time_limit_s: float
) -> list[int] | None:
    n = len(ordered_nodes)
    try:
        solver = mod.Highs()
        solver.setOptionValue("threads", 1)
        solver.setOptionValue("time_limit", float(time_limit_s))
        solver.setOptionValue("output_flag", False)
        x_var = {
            (u, v): solver.addBinary(name=f"x_{u}_{v}")
            for u in ordered_nodes
            for v in ordered_nodes
            if u != v
        }
        u_var = {u: solver.addVariable(lb=0.0, ub=float(n - 1), name=f"u_{u}") for u in ordered_nodes}
        obj = [float(edges.get((u, v), 0.0)) * var for (u, v), var in x_var.items()]
        for u in ordered_nodes:
            solver.addConstr(sum(x_var[(u, v)] for v in ordered_nodes if v != u) <= 1)
            solver.addConstr(sum(x_var[(v, u)] for v in ordered_nodes if v != u) <= 1)
        solver.addConstr(sum(x_var.values()) == n - 1)
        for u in ordered_nodes:
            for v in ordered_nodes:
                if u != v:
                    solver.addConstr(u_var[u] - u_var[v] + n * x_var[(u, v)] <= n - 1)
        if obj:
            solver.maximize(sum(obj[1:], obj[0]))
            if "Optimal" in str(solver.getModelStatus()):
                sol = solver.getSolution()
                return sorted(
                    ordered_nodes,
                    key=lambda node: (
                        float(solver.val(u_var[node])) if hasattr(solver, "val") else float(sol.get(u_var[node], 0.0)),
                        node,
                    ),
                )
    except Exception:
        return None
    return None


def solve_open_path_milp(
    nodes: Sequence[int],
    edges: Mapping[tuple[int, int], float],
    *,
    highspy_module: Any | None = None,
    time_limit_s: float = 1.0,
) -> tuple[list[int], str]:
    """Open-Path MILP (`HiGHS`, `|C| <= 40`, MTZ subtour elimination) with deterministic fallback."""
    ordered_nodes = sorted(nodes)
    n = len(ordered_nodes)
    if n <= 1:
        return ordered_nodes, "trivial"
    mod = highspy_module
    if mod is None and n <= DEFAULT_MILP_MAX_NODES:
        try:
            import highspy  # type: ignore[import-not-found]

            mod = highspy
        except Exception:
            mod = None
    if mod is not None and n <= DEFAULT_MILP_MAX_NODES:
        milp_order = _solve_highs_open_path(mod, ordered_nodes, edges, time_limit_s)
        if milp_order is not None:
            return milp_order, "highs_open_path_milp"
    if n <= 12:
        return _solve_open_path_dp(ordered_nodes, edges), "exact_dp_fallback"
    mw_order, _ = solve_mwfas_lr_reach_rank(ordered_nodes, edges)
    return _refine_open_path_2opt(mw_order, edges), "mwfas_2opt_fallback"


__all__ = [
    "DEFAULT_KAPPA_MAX",
    "DEFAULT_MILP_MAX_NODES",
    "HodgeRankResult",
    "_refine_open_path_2opt",
    "_solve_linear_system",
    "_solve_open_path_dp",
    "compute_hodgerank",
    "solve_mwfas_lr_reach_rank",
    "solve_open_path_milp",
]
