"""Isolated Level 2 solver worker (OR-Tools CP-SAT / exact_rational_mbd; fail-closed SCIP)."""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Mapping, Sequence
from fractions import Fraction
from typing import Any

from adapters.ocr.verifier.hc4 import eval_factor_consistent, run_hc4
from adapters.ocr.verifier.mbd import AssumptionOption, hs_tree_unified_mbd, quickxplain
from adapters.ocr.verifier.models import (
    AUTHOR_DEFECT_PRIOR_DEFAULT,
    OOV_NLL_DEFAULT,
    Assumption,
    Diagnosis,
    MathFactor,
    MathGraph,
    MathNode,
    RatInterval,
    format_fraction,
    parse_exact_decimal,
    parse_exact_fraction,
)
from adapters.ocr.verifier.rational import exceeds_int64_safe_limit
from adapters.ocr.verifier.solver_backends import (
    CpsatPrecheckResult,
    _solve_component_ortools,
    current_peak_rss_kib,
    detect_available_backends,
    select_solver_backend,
)
from adapters.ocr.verifier.solver_single_var import (
    _node_assumption_cost,
    _solve_single_variable,
    _verify_suggestion_restores_factor,
)


def _factor_conflict_labels(
    factors: Sequence[MathFactor],
    options: Mapping[tuple[str, str], AssumptionOption],
    waived_cells: set[str],
) -> tuple[tuple[str, str], ...]:
    lbls: list[tuple[str, str]] = []
    for f in factors:
        if ("eq", f.factor_id) in options:
            lbls.append(("eq", f.factor_id))
        for nid in (*f.inputs, f.output):
            if ("cell", nid) in options and nid not in waived_cells:
                lbls.append(("cell", nid))
    return tuple(sorted(set(lbls)))


def _build_assumption_options(
    graph: MathGraph,
    comp_factors: Sequence[MathFactor],
    nodes_by_id: Mapping[str, MathNode],
    base_domains: Mapping[str, RatInterval | None],
) -> tuple[dict[tuple[str, str], AssumptionOption], dict[str, int]]:
    oov_prior = parse_exact_decimal(graph.oov_nll_prior) or OOV_NLL_DEFAULT
    default_author = parse_exact_decimal(graph.author_defect_prior) or AUTHOR_DEFECT_PRIOR_DEFAULT
    node_factor_count: dict[str, int] = {}
    node_in_prod: set[str] = set()
    for f in comp_factors:
        for nid in (*f.inputs, f.output) + ((f.addon_node,) if f.addon_node else ()):
            node_factor_count[nid] = node_factor_count.get(nid, 0) + 1
            if f.kind in ("prod_round", "dual_prod_round", "ratio_round"):
                node_in_prod.add(nid)

    options: dict[tuple[str, str], AssumptionOption] = {}
    failing = [f for f in comp_factors if not eval_factor_consistent(f, base_domains, default_scale=graph.scale_unit)]
    for f in failing:
        f_cost = parse_exact_decimal(f.author_defect_prior) or default_author
        options[("eq", f.factor_id)] = AssumptionOption("eq", f.factor_id, f_cost, None)
        for nid in (*f.inputs, f.output):
            node = nodes_by_id.get(nid)
            if node is None or node.state == "empty":
                continue
            suggested = _solve_single_variable(f, nid, nodes_by_id, default_scale=graph.scale_unit)
            if suggested is not None and not _verify_suggestion_restores_factor(
                f, nid, suggested, nodes_by_id, base_domains, default_scale=graph.scale_unit
            ):
                suggested = None
            cost = _node_assumption_cost(node, suggested, oov_prior=oov_prior, in_sum_only=(nid not in node_in_prod))
            lbl = ("cell", nid)
            prev = options.get(lbl)
            if prev is None or cost < prev.cost:
                s_str = format_fraction(suggested, node.decimals) if suggested is not None else None
                options[lbl] = AssumptionOption("cell", nid, cost, s_str)
    return options, node_factor_count


def _relaxed_trial_domains(
    base_domains: Mapping[str, RatInterval | None],
    nodes_by_id: Mapping[str, MathNode],
    waived_cells: set[str],
) -> dict[str, RatInterval | None]:
    trial = dict(base_domains)
    for cid in waived_cells:
        node = nodes_by_id.get(cid)
        if node is None:
            continue
        hi = parse_exact_fraction(node.upper_bound) if node.upper_bound is not None else None
        lo = (-hi if hi is not None else None) if node.allow_negative else Fraction(0)
        trial[cid] = RatInterval(lo, hi, (hi is not None) if node.allow_negative else True, hi is not None)
    return trial


def _joint_repair_conflict(
    cid: str,
    comp_factors: Sequence[MathFactor],
    nodes_by_id: Mapping[str, MathNode],
    trial_domains: Mapping[str, RatInterval | None],
    waived_eq: set[str],
    waived_cells: set[str],
    options: Mapping[tuple[str, str], AssumptionOption],
    default_scale: int,
) -> tuple[tuple[str, str], ...] | None:
    repairs: list[Fraction] = []
    for f in comp_factors:
        if f.factor_id in waived_eq or cid not in (*f.inputs, f.output):
            continue
        if any(nid in waived_cells and nid != cid for nid in (*f.inputs, f.output)):
            continue
        rep = _solve_single_variable(f, cid, nodes_by_id, default_scale=default_scale)
        if rep is not None:
            repairs.append(rep)
    if len(repairs) < 2:
        return None
    joint_dom = dict(trial_domains)
    joint_dom[cid] = RatInterval.point(repairs[0])
    bad = [
        f
        for f in comp_factors
        if f.factor_id not in waived_eq
        and cid in (*f.inputs, f.output)
        and not eval_factor_consistent(f, joint_dom, default_scale=default_scale)
    ]
    lbls = _factor_conflict_labels(bad, options, waived_cells)
    return lbls if lbls else None


def _find_component_conflict(
    waived: frozenset[tuple[str, str]],
    *,
    comp_factors: Sequence[MathFactor],
    nodes_by_id: Mapping[str, MathNode],
    base_domains: Mapping[str, RatInterval | None],
    options: Mapping[tuple[str, str], AssumptionOption],
    node_factor_count: Mapping[str, int],
    default_scale: int,
) -> tuple[tuple[str, str], ...] | None:
    waived_eq = {tid for k, tid in waived if k == "eq"}
    waived_cells = {tid for k, tid in waived if k == "cell"}
    trial_domains = _relaxed_trial_domains(base_domains, nodes_by_id, waived_cells)
    for f in comp_factors:
        if f.factor_id not in waived_eq and not eval_factor_consistent(f, trial_domains, default_scale=default_scale):
            return _factor_conflict_labels((f,), options, waived_cells)
    for cid in waived_cells:
        if node_factor_count.get(cid, 0) < 2:
            continue
        conflict = _joint_repair_conflict(
            cid, comp_factors, nodes_by_id, trial_domains, waived_eq, waived_cells, options, default_scale
        )
        if conflict is not None:
            return conflict
    return None


def solve_component(
    graph: MathGraph,
    comp_factor_ids: Sequence[str],
    comp_node_ids: Sequence[str],
    *,
    require_vipr: bool = False,
    random_seed: int = 42,
    max_diagnoses: int = 5,
) -> tuple[str, tuple[str, ...], tuple[Diagnosis, ...]]:
    """Run QuickXplain MUS + Unified MBD on one active inconsistent component."""
    nodes_by_id = {n.node_id: n for n in graph.nodes}
    factors_by_id = {f.factor_id: f for f in graph.factors}
    comp_factors = [factors_by_id[fid] for fid in comp_factor_ids if fid in factors_by_id]
    base_domains = {nid: nodes_by_id[nid].initial_domain() for nid in comp_node_ids if nid in nodes_by_id}

    needs_big = any(
        (val := parse_exact_fraction(nodes_by_id[nid].observed_value)) is not None
        and exceeds_int64_safe_limit(val, nodes_by_id[nid].decimals)
        for nid in comp_node_ids
        if nid in nodes_by_id and nodes_by_id[nid].observed_value is not None
    )
    backend, _cpsat = select_solver_backend(
        graph, comp_factors, comp_node_ids, needs_big=needs_big, require_vipr=require_vipr, random_seed=random_seed
    )

    def _factors_consistent(fids: tuple[str, ...]) -> bool:
        sub = [factors_by_id[fid] for fid in fids if fid in factors_by_id]
        return all(eval_factor_consistent(f, base_domains, default_scale=graph.scale_unit) for f in sub)

    mus_ids = quickxplain((), sorted(f.factor_id for f in comp_factors), _factors_consistent)
    if not mus_ids:
        mus_ids = tuple(sorted(f.factor_id for f in comp_factors))

    options, node_factor_count = _build_assumption_options(graph, comp_factors, nodes_by_id, base_domains)
    diagnoses = hs_tree_unified_mbd(
        options,
        lambda waived: _find_component_conflict(
            waived,
            comp_factors=comp_factors,
            nodes_by_id=nodes_by_id,
            base_domains=base_domains,
            options=options,
            node_factor_count=node_factor_count,
            default_scale=graph.scale_unit,
        ),
        max_diagnoses=max_diagnoses,
    )
    return backend, mus_ids, diagnoses


def run_level2_subprocess(
    graph: MathGraph,
    comp_factor_ids: Sequence[str],
    comp_node_ids: Sequence[str],
    *,
    require_vipr: bool = False,
    random_seed: int = 42,
    timeout_s: int = 30,
) -> tuple[str, tuple[str, ...], tuple[Diagnosis, ...], int]:
    """Execute Level 2 solver in an isolated Python subprocess and report peak RSS KiB."""
    payload = json.dumps(
        {
            "graph": graph.to_dict(),
            "comp_factor_ids": list(comp_factor_ids),
            "comp_node_ids": list(comp_node_ids),
            "require_vipr": require_vipr,
            "random_seed": random_seed,
        },
        ensure_ascii=False,
    )
    proc = subprocess.run(  # noqa: S603 - isolated worker_cli invocation with sys.executable and list argv
        [sys.executable, "-B", "-m", "adapters.ocr.verifier.worker_cli"],
        input=payload,
        text=True,
        capture_output=True,
        timeout=timeout_s,
        check=True,
    )
    data = json.loads(proc.stdout)
    diags = tuple(
        Diagnosis(
            rank=int(d["rank"]),
            assumptions=tuple(
                Assumption(a["kind"], a["target_id"], str(a["cost"]), a.get("suggested_value"))
                for a in d["assumptions"]
            ),
            total_cost=str(d["total_cost"]),
            posterior_weight=str(d["posterior_weight"]),
        )
        for d in data["diagnoses"]
    )
    return (
        str(data["solver_backend"]),
        tuple(str(x) for x in data["mus_factors"]),
        diags,
        int(data.get("peak_rss_kib", 0)),
    )


def run_full_check_in_worker(graph_dict: Mapping[str, Any]) -> dict[str, Any]:
    """Helper used by worker_cli for full end-to-end subprocess RSS benchmarking."""
    graph = MathGraph.from_dict(graph_dict)
    hc4 = run_hc4(graph)
    return {
        "graph_id": graph.graph_id,
        "components": len(hc4.components),
        "peak_rss_kib": current_peak_rss_kib(),
    }


__all__ = [
    "CpsatPrecheckResult",
    "_node_assumption_cost",
    "_solve_component_ortools",
    "_solve_single_variable",
    "_verify_suggestion_restores_factor",
    "current_peak_rss_kib",
    "detect_available_backends",
    "run_full_check_in_worker",
    "run_level2_subprocess",
    "select_solver_backend",
    "solve_component",
]
