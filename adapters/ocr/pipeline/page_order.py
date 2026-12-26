"""Scrambled page ordering (HodgeRank + MWFAS LR-Reach-Rank + Open-Path MILP)
and logistic `missing_page_gap` hard barrier.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
import hashlib
import json
import math
from typing import Any

from adapters.ocr.pipeline.headers import tokenize_num_slots
from adapters.ocr.pipeline.incremental import GraphLink, PartGapRecord
from adapters.ocr.pipeline.summary import PageStructuralSummary

WEIGHT_PAGINATION = 5.0
WEIGHT_CF_BF = 4.0
WEIGHT_ROW_INDEX = 3.0
WEIGHT_WRAP = 1.5
WEIGHT_PHYSICAL = 0.25

DEFAULT_KAPPA_MAX = 0.25
DEFAULT_MILP_MAX_NODES = 40
DEFAULT_MISSING_PROB_MIN = 0.50

_METHOD_ORDER = hashlib.sha256(b"page-order-hodgerank-mwfas-milp/1").hexdigest()
_METHOD_MISSING = hashlib.sha256(b"missing-page-gap-logistic/1").hexdigest()


@dataclass(frozen=True)
class HodgeRankResult:
    scores: dict[int, float]
    kappa_cyc: float
    order_conflict: bool

@dataclass(frozen=True)
class PrecedenceGraph:
    nodes: tuple[int, ...]
    edges: dict[tuple[int, int], float]
    reasons: dict[tuple[int, int], tuple[str, ...]]

@dataclass(frozen=True)
class MissingPageGap:
    left_page: int
    right_page: int
    probability: float
    features: dict[str, float]
    part_gap: PartGapRecord
    link: GraphLink

@dataclass(frozen=True)
class PageOrderResult:
    ordered_pages: tuple[PageStructuralSummary, ...]
    order_conflicts: tuple[PartGapRecord, ...]
    missing_gaps: tuple[MissingPageGap, ...]
    hard_barriers: frozenset[tuple[int, int]]
    hodgerank_kappa_max: float
    solver_backend: str
    removed_feedback_arcs: tuple[tuple[int, int], ...]

def _quantize_x_sig(axes: Sequence[float]) -> tuple[int, ...]:
    return tuple(round(v * 20) for v in axes[:12]) if axes else ()


def cluster_pages(
    summaries: Sequence[PageStructuralSummary],
    running_headers: Mapping[int, str] | None = None,
) -> list[list[PageStructuralSummary]]:
    """Cluster pages by running header template, orientation, and quantized X-axis signature."""
    clusters: dict[tuple[str, str, tuple[int, ...]], list[PageStructuralSummary]] = defaultdict(list)
    for s in summaries:
        hdr = ""
        if running_headers and s.page_no in running_headers:
            hdr = running_headers[s.page_no]
        elif s.top_lines:
            hdr = tokenize_num_slots(s.top_lines[0])
        key = (hdr, s.orientation, _quantize_x_sig(s.x_axes_norm))
        clusters[key].append(s)
    return [clusters[k] for k in sorted(clusters)]


def _pair_evidence(u: PageStructuralSummary, v: PageStructuralSummary) -> tuple[float, list[str]]:
    weight, reasons = 0.0, []
    if u.page_number_label is not None and v.page_number_label is not None:
        pu, tu = u.page_number_label
        pv, tv = v.page_number_label
        if (tu is None or tv is None or tu == tv) and pv == pu + 1:
            weight += WEIGHT_PAGINATION; reasons.append("pagination_next")
    if u.carry_forward is not None and v.brought_forward is not None and Decimal(u.carry_forward) == Decimal(v.brought_forward):
        weight += WEIGHT_CF_BF; reasons.append("cf_eq_bf")
    if u.last_row_index is not None and v.first_row_index is not None and v.first_row_index == u.last_row_index + 1:
        weight += WEIGHT_ROW_INDEX; reasons.append("row_index_next")
    if u.has_trailing_wrap and v.has_leading_wrap:
        weight += WEIGHT_WRAP; reasons.append("text_wrap_continuation")
    if v.page_no == u.page_no + 1:
        weight += WEIGHT_PHYSICAL; reasons.append("physical_next")
    return weight, reasons


def build_precedence_graph(cluster: Sequence[PageStructuralSummary]) -> PrecedenceGraph:
    nodes = tuple(sorted(s.page_no for s in cluster))
    edges: dict[tuple[int, int], float] = {}
    reasons: dict[tuple[int, int], tuple[str, ...]] = {}
    for u in cluster:
        for v in cluster:
            if u.page_no == v.page_no:
                continue
            w, r = _pair_evidence(u, v)
            if w > 0.0:
                edges[(u.page_no, v.page_no)] = w
                reasons[(u.page_no, v.page_no)] = tuple(r)
    return PrecedenceGraph(nodes=nodes, edges=edges, reasons=reasons)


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
            # Prefer positive flow from i -> j (so s_j - s_i approximates Y_ij).
            pairs.append((key[0], key[1], cap, (wij - wji) / cap))
    if not pairs:
        return HodgeRankResult({u: 0.0 for u in nodes}, 0.0, False)

    # Solve Laplacian L * s = b with gauge s[0] = 0.
    lap = [[0.0] * n for _ in range(n)]
    rhs = [0.0] * n
    for i, j, cap, yij in pairs:
        lap[i][i] += cap
        lap[j][j] += cap
        lap[i][j] -= cap
        lap[j][i] -= cap
        # Gradient matches s[j] - s[i] ~ yij.
        rhs[j] += cap * yij
        rhs[i] -= cap * yij

    if n <= 60:
        sub_mat = [lap[r][1:] for r in range(1, n)]
        sub_rhs = rhs[1:]
        sol = [0.0] + _solve_linear_system(sub_mat, sub_rhs)
    else:
        # Deterministic Jacobi/CG-style relaxation for large clusters.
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

    num = 0.0
    den = 0.0
    for i, j, cap, yij in pairs:
        grad = sol[j] - sol[i]
        num += cap * (yij - grad) ** 2
        den += cap * (yij ** 2)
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
    """LR-Reach-Rank Minimum Weight Feedback Arc Set returning `(linear_order, removed_arcs)`."""
    remaining = set(nodes)
    left: list[int] = []
    right: list[int] = []
    while remaining:
        # Sinks -> right, sources -> left, otherwise pick node with largest (out - in) ratio.
        sinks = sorted(u for u in remaining if not any((u, v) in edges and v in remaining for v in remaining))
        if sinks:
            u = sinks[0]
            right.append(u)
            remaining.remove(u)
            continue
        sources = sorted(u for u in remaining if not any((v, u) in edges and v in remaining for v in remaining))
        if sources:
            u = sources[0]
            left.append(u)
            remaining.remove(u)
            continue
        best = max(
            sorted(remaining),
            key=lambda u: (
                sum(edges.get((u, v), 0.0) for v in remaining if v != u)
                - sum(edges.get((v, u), 0.0) for v in remaining if v != u),
                -u,
            ),
        )
        left.append(best)
        remaining.remove(best)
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
                    order = sorted(
                        ordered_nodes,
                        key=lambda node: (
                            float(solver.val(u_var[node])) if hasattr(solver, "val") else float(sol.get(u_var[node], 0.0)),
                            node,
                        ),
                    )
                    return order, "highs_open_path_milp"
        except Exception:
            pass
    if n <= 12:
        return _solve_open_path_dp(ordered_nodes, edges), "exact_dp_fallback"
    mw_order, _ = solve_mwfas_lr_reach_rank(ordered_nodes, edges)
    # Deterministic adjacent 2-opt refinement.
    improved = True
    while improved:
        improved = False
        for i in range(n - 1):
            a, b = mw_order[i], mw_order[i + 1]
            cur_w = edges.get((a, b), 0.0)
            rev_w = edges.get((b, a), 0.0)
            if rev_w > cur_w + 1e-9:
                mw_order[i], mw_order[i + 1] = b, a
                improved = True
    return mw_order, "mwfas_2opt_fallback"


def missing_page_probability(
    u: PageStructuralSummary,
    v: PageStructuralSummary,
) -> tuple[float, dict[str, float]]:
    """Logistic model predicting a missing intermediate page between `u` and `v`."""
    feats: dict[str, float] = {
        "page_num_jump": 0.0,
        "consecutive_page_num": 0.0,
        "row_index_jump": 0.0,
        "consecutive_row_index": 0.0,
        "cf_bf_mismatch": 0.0,
        "cf_bf_match": 0.0,
        "header_break": 0.0,
    }
    if u.page_number_label is not None and v.page_number_label is not None:
        pu, tu = u.page_number_label
        pv, tv = v.page_number_label
        same_total = tu is None or tv is None or tu == tv
        if same_total:
            if pv > pu + 1:
                feats["page_num_jump"] = 1.0
            elif pv == pu + 1:
                feats["consecutive_page_num"] = 1.0
    if u.last_row_index is not None and v.first_row_index is not None:
        if v.first_row_index > u.last_row_index + 1:
            feats["row_index_jump"] = 1.0
        elif v.first_row_index == u.last_row_index + 1:
            feats["consecutive_row_index"] = 1.0
    if u.carry_forward is not None and v.brought_forward is not None:
        if Decimal(u.carry_forward) != Decimal(v.brought_forward):
            feats["cf_bf_mismatch"] = 1.0
        else:
            feats["cf_bf_match"] = 1.0
    if u.top_lines and v.top_lines and tokenize_num_slots(u.top_lines[0]) != tokenize_num_slots(v.top_lines[0]):
        feats["header_break"] = 1.0
    logit = (
        -2.2
        + 4.0 * feats["page_num_jump"]
        - 3.0 * feats["consecutive_page_num"]
        + 2.5 * feats["row_index_jump"]
        - 2.0 * feats["consecutive_row_index"]
        + 3.5 * feats["cf_bf_mismatch"]
        - 3.0 * feats["cf_bf_match"]
        + 0.8 * feats["header_break"]
    )
    prob = 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, logit))))
    return round(prob, 6), feats


def recover_page_order(
    summaries: Sequence[PageStructuralSummary],
    *,
    snap: str,
    running_headers: Mapping[int, str] | None = None,
    kappa_threshold: float = DEFAULT_KAPPA_MAX,
    missing_threshold: float = DEFAULT_MISSING_PROB_MIN,
    highspy_module: Any | None = None,
) -> PageOrderResult:
    """Recover order of scrambled pages, flag cycle conflicts, and emit `missing_page_gap` barriers."""
    by_no = {s.page_no: s for s in summaries}
    clusters = cluster_pages(summaries, running_headers=running_headers)
    ordered_all: list[PageStructuralSummary] = []
    conflicts: list[PartGapRecord] = []
    removed_arcs: list[tuple[int, int]] = []
    kappa_max = 0.0
    backend = "trivial"
    ord_counter = len(summaries) + 1

    for cluster in clusters:
        if len(cluster) == 1:
            ordered_all.append(cluster[0])
            continue
        graph = build_precedence_graph(cluster)
        hr = compute_hodgerank(graph.nodes, graph.edges, kappa_threshold=kappa_threshold)
        kappa_max = max(kappa_max, hr.kappa_cyc)
        _, rem = solve_mwfas_lr_reach_rank(graph.nodes, graph.edges)
        removed_arcs.extend(rem)
        if hr.order_conflict:
            proof = hashlib.sha256(json.dumps({"kappa": hr.kappa_cyc, "nodes": list(graph.nodes)}, sort_keys=True).encode("utf-8")).hexdigest()
            conflicts.append(PartGapRecord(
                snap=snap, part=f"order-conflict-{cluster[0].page_no}", ordinal=ord_counter,
                locator={"kind": "order_conflict", "pages": list(graph.nodes), "kappa_cyc": hr.kappa_cyc},
                acl="acl", reason="order_conflict_gap", proof=proof, blocks=0, state="gap",
            ))
            ord_counter += 1
            ordered_all.extend(sorted(cluster, key=lambda s: s.page_no))
            backend = "order_conflict_fail_closed"
            continue
        path, backend = solve_open_path_milp(graph.nodes, graph.edges, highspy_module=highspy_module)
        ordered_all.extend(by_no[pno] for pno in path)

    missing_gaps: list[MissingPageGap] = []
    hard_barriers: set[tuple[int, int]] = set()
    for left, right in zip(ordered_all, ordered_all[1:]):
        prob, feats = missing_page_probability(left, right)
        if prob >= missing_threshold:
            proof = hashlib.sha256(json.dumps({"left": left.page_no, "right": right.page_no, "prob": prob, "feats": feats}, sort_keys=True).encode("utf-8")).hexdigest()
            part_gap = PartGapRecord(
                snap=snap, part=f"gap-{left.page_no}-{right.page_no}", ordinal=ord_counter,
                locator={"kind": "missing_page_gap", "after_page": left.page_no, "before_page": right.page_no, "prob": prob},
                acl="acl", reason="missing_page_gap", proof=proof, blocks=0, state="gap",
            )
            ord_counter += 1
            link = GraphLink(src=snap, a=left.anchor_ref, dst=snap, b=right.anchor_ref, relation="missing_gap_before", method=_METHOD_MISSING, certainty=prob)
            missing_gaps.append(MissingPageGap(left.page_no, right.page_no, prob, feats, part_gap, link))
            hard_barriers.add((left.page_no, right.page_no))

    return PageOrderResult(
        ordered_pages=tuple(ordered_all), order_conflicts=tuple(conflicts),
        missing_gaps=tuple(missing_gaps), hard_barriers=frozenset(hard_barriers),
        hodgerank_kappa_max=kappa_max, solver_backend=backend, removed_feedback_arcs=tuple(removed_arcs),
    )
