"""Scrambled page ordering (HodgeRank + MWFAS LR-Reach-Rank + Open-Path MILP)
and logistic `missing_page_gap` hard barrier.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from adapters.ocr.pipeline.headers import tokenize_num_slots
from adapters.ocr.pipeline.incremental import GraphLink, PartGapRecord
from adapters.ocr.pipeline.page_order_solvers import (
    DEFAULT_KAPPA_MAX,
    DEFAULT_MILP_MAX_NODES,
    HodgeRankResult,
    _refine_open_path_2opt,
    _solve_linear_system,
    _solve_open_path_dp,
    compute_hodgerank,
    solve_mwfas_lr_reach_rank,
    solve_open_path_milp,
)
from adapters.ocr.pipeline.summary import PageStructuralSummary

WEIGHT_PAGINATION = 5.0
WEIGHT_CF_BF = 4.0
WEIGHT_ROW_INDEX = 3.0
WEIGHT_WRAP = 1.5
WEIGHT_PHYSICAL = 0.25

DEFAULT_MISSING_PROB_MIN = 0.50

_METHOD_ORDER = hashlib.sha256(b"page-order-hodgerank-mwfas-milp/1").hexdigest()
_METHOD_MISSING = hashlib.sha256(b"missing-page-gap-logistic/1").hexdigest()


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
            weight += WEIGHT_PAGINATION
            reasons.append("pagination_next")
    if (
        u.carry_forward is not None
        and v.brought_forward is not None
        and Decimal(u.carry_forward) == Decimal(v.brought_forward)
    ):
        weight += WEIGHT_CF_BF
        reasons.append("cf_eq_bf")
    if u.last_row_index is not None and v.first_row_index is not None and v.first_row_index == u.last_row_index + 1:
        weight += WEIGHT_ROW_INDEX
        reasons.append("row_index_next")
    if u.has_trailing_wrap and v.has_leading_wrap:
        weight += WEIGHT_WRAP
        reasons.append("text_wrap_continuation")
    if v.page_no == u.page_no + 1:
        weight += WEIGHT_PHYSICAL
        reasons.append("physical_next")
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
        if tu is None or tv is None or tu == tv:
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
            proof = hashlib.sha256(
                json.dumps({"kappa": hr.kappa_cyc, "nodes": list(graph.nodes)}, sort_keys=True).encode("utf-8")
            ).hexdigest()
            conflicts.append(
                PartGapRecord(
                    snap=snap,
                    part=f"order-conflict-{cluster[0].page_no}",
                    ordinal=ord_counter,
                    locator={"kind": "order_conflict", "pages": list(graph.nodes), "kappa_cyc": hr.kappa_cyc},
                    acl="acl",
                    reason="order_conflict_gap",
                    proof=proof,
                    blocks=0,
                    state="gap",
                )
            )
            ord_counter += 1
            ordered_all.extend(sorted(cluster, key=lambda s: s.page_no))
            backend = "order_conflict_fail_closed"
            continue
        path, backend = solve_open_path_milp(graph.nodes, graph.edges, highspy_module=highspy_module)
        ordered_all.extend(by_no[pno] for pno in path)

    missing_gaps: list[MissingPageGap] = []
    hard_barriers: set[tuple[int, int]] = set()
    for left, right in zip(ordered_all, ordered_all[1:], strict=False):
        prob, feats = missing_page_probability(left, right)
        if prob >= missing_threshold:
            proof = hashlib.sha256(
                json.dumps(
                    {"left": left.page_no, "right": right.page_no, "prob": prob, "feats": feats}, sort_keys=True
                ).encode("utf-8")
            ).hexdigest()
            part_gap = PartGapRecord(
                snap=snap,
                part=f"gap-{left.page_no}-{right.page_no}",
                ordinal=ord_counter,
                locator={
                    "kind": "missing_page_gap",
                    "after_page": left.page_no,
                    "before_page": right.page_no,
                    "prob": prob,
                },
                acl="acl",
                reason="missing_page_gap",
                proof=proof,
                blocks=0,
                state="gap",
            )
            ord_counter += 1
            link = GraphLink(
                src=snap,
                a=left.anchor_ref,
                dst=snap,
                b=right.anchor_ref,
                relation="missing_gap_before",
                method=_METHOD_MISSING,
                certainty=prob,
            )
            missing_gaps.append(MissingPageGap(left.page_no, right.page_no, prob, feats, part_gap, link))
            hard_barriers.add((left.page_no, right.page_no))

    return PageOrderResult(
        ordered_pages=tuple(ordered_all),
        order_conflicts=tuple(conflicts),
        missing_gaps=tuple(missing_gaps),
        hard_barriers=frozenset(hard_barriers),
        hodgerank_kappa_max=kappa_max,
        solver_backend=backend,
        removed_feedback_arcs=tuple(removed_arcs),
    )


__all__ = [
    "DEFAULT_KAPPA_MAX",
    "DEFAULT_MILP_MAX_NODES",
    "DEFAULT_MISSING_PROB_MIN",
    "WEIGHT_CF_BF",
    "WEIGHT_PAGINATION",
    "WEIGHT_PHYSICAL",
    "WEIGHT_ROW_INDEX",
    "WEIGHT_WRAP",
    "HodgeRankResult",
    "MissingPageGap",
    "PageOrderResult",
    "PrecedenceGraph",
    "_refine_open_path_2opt",
    "_solve_linear_system",
    "_solve_open_path_dp",
    "build_precedence_graph",
    "cluster_pages",
    "compute_hodgerank",
    "missing_page_probability",
    "recover_page_order",
    "solve_mwfas_lr_reach_rank",
    "solve_open_path_milp",
]
