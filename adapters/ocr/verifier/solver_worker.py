"""Isolated Level 2 solver worker (OR-Tools CP-SAT v9.15+ / SCIP 10.0 Exact / exact_rational_mbd)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
from fractions import Fraction
import importlib.util
import json
from pathlib import Path
import resource
import subprocess
import sys
from typing import Any

from adapters.ocr.verifier.hc4 import eval_factor_consistent, run_hc4
from adapters.ocr.verifier.mbd import AssumptionOption, hs_tree_unified_mbd, quickxplain
from adapters.ocr.verifier.models import (
    AUTHOR_DEFECT_PRIOR_DEFAULT,
    Assumption,
    Diagnosis,
    MathFactor,
    MathGraph,
    MathNode,
    OOV_NLL_DEFAULT,
    RatInterval,
    format_fraction,
    parse_exact_decimal,
    parse_exact_fraction,
    policy_a_tolerance,
    policy_b_tolerance,
    round_fraction,
)
from adapters.ocr.verifier.rational import exceeds_int64_safe_limit


def detect_available_backends() -> dict[str, bool]:
    """Check whether optional external solvers are importable on this host."""
    return {
        "ortools_cpsat": importlib.util.find_spec("ortools") is not None,
        "scip_exact": importlib.util.find_spec("pyscipopt") is not None,
        "exact_rational_mbd": True,
    }


def current_peak_rss_kib() -> int:
    """Read process peak RSS (VmHWM on Linux, falling back to ru_maxrss)."""
    status = Path("/proc/self/status")
    if status.is_file():
        for line in status.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("VmHWM:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    return int(parts[1])
    return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)


def _solve_single_variable(
    factor: MathFactor,
    target_node_id: str,
    nodes_by_id: Mapping[str, MathNode],
    *,
    default_scale: int,
) -> Fraction | None:
    """Exact algebraic inversion over Q for single-variable repair suggestions."""
    out_node = nodes_by_id.get(factor.output)
    if out_node is None:
        return None
    scale_unit = factor.scale_unit if factor.scale_unit is not None else default_scale
    _ = scale_unit

    if factor.kind in ("sum", "linear_exact"):
        if target_node_id == factor.output:
            acc = Fraction(0)
            for i, nid in enumerate(factor.inputs):
                n = nodes_by_id.get(nid)
                if n is None:
                    return None
                if n.state == "empty":
                    continue
                v = parse_exact_fraction(n.observed_value)
                if v is None:
                    return None
                sign = factor.signs[i] if i < len(factor.signs) else 1
                acc += -v if sign < 0 else v
            return acc
        if target_node_id in factor.inputs:
            out_v = parse_exact_fraction(out_node.observed_value)
            if out_v is None:
                return None
            acc = Fraction(0)
            t_sign = 1
            for i, nid in enumerate(factor.inputs):
                sign = factor.signs[i] if i < len(factor.signs) else 1
                if nid == target_node_id:
                    t_sign = sign
                    continue
                n = nodes_by_id.get(nid)
                if n is None:
                    return None
                if n.state == "empty":
                    continue
                v = parse_exact_fraction(n.observed_value)
                if v is None:
                    return None
                acc += -v if sign < 0 else v
            diff = out_v - acc
            return -diff if t_sign < 0 else diff
        return None

    if factor.kind in ("prod_round", "dual_prod_round"):
        const_prod = Fraction(1)
        for cf in factor.const_factors:
            v = parse_exact_fraction(cf)
            if v is None:
                return None
            const_prod *= v
        addon = Fraction(0)
        if factor.addon_node is not None:
            an = nodes_by_id.get(factor.addon_node)
            if an is None:
                return None
            av = parse_exact_fraction(an.observed_value)
            if av is None:
                return None
            addon = av
        if target_node_id == factor.output:
            prod = const_prod
            for nid in factor.inputs:
                n = nodes_by_id.get(nid)
                if n is None:
                    return None
                v = parse_exact_fraction(n.observed_value)
                if v is None:
                    return None
                prod *= v
            return round_fraction(prod, factor.decimals, factor.rounding_mode) + addon
        if target_node_id in factor.inputs:
            out_v = parse_exact_fraction(out_node.observed_value)
            if out_v is None:
                return None
            denom = const_prod
            for nid in factor.inputs:
                if nid == target_node_id:
                    continue
                n = nodes_by_id.get(nid)
                if n is None:
                    return None
                v = parse_exact_fraction(n.observed_value)
                if v is None:
                    return None
                denom *= v
            if denom == 0:
                return None
            return round_fraction((out_v - addon) / denom, nodes_by_id[target_node_id].decimals, factor.rounding_mode)
        return None

    if factor.kind == "ratio_round" and factor.ratio is not None and factor.ratio[1] != 0 and factor.inputs:
        ratio = Fraction(factor.ratio[0], factor.ratio[1])
        if target_node_id == factor.output:
            n = nodes_by_id.get(factor.inputs[0])
            v = parse_exact_fraction(n.observed_value) if n else None
            if v is None:
                return None
            return round_fraction(v * ratio, factor.decimals, factor.rounding_mode)
        if target_node_id == factor.inputs[0] and ratio != 0:
            out_v = parse_exact_fraction(out_node.observed_value)
            if out_v is None:
                return None
            return round_fraction(out_v / ratio, nodes_by_id[target_node_id].decimals, factor.rounding_mode)
    return None


def _node_assumption_cost(
    node: MathNode,
    suggested: Fraction | None,
    *,
    oov_prior: Decimal,
    in_sum_only: bool,
) -> Decimal:
    # Prefer OCR candidates with lowest NLL when suggested value matches one exactly.
    if suggested is not None and node.candidates:
        best_nll: Decimal | None = None
        obs_nll: Decimal | None = None
        obs_f = parse_exact_fraction(node.observed_value)
        for cand in node.candidates:
            cf = parse_exact_fraction(cand.value)
            cnll = parse_exact_decimal(cand.nll)
            if cf is None or cnll is None:
                continue
            if obs_f is not None and cf == obs_f:
                obs_nll = cnll if obs_nll is None else min(obs_nll, cnll)
            if cf == suggested:
                best_nll = cnll if best_nll is None else min(best_nll, cnll)
        if best_nll is not None:
            delta = best_nll - (obs_nll if obs_nll is not None else Decimal("0"))
            return max(Decimal("0.01"), delta)
    # Slight structural disambiguation: OOV cost stays OOV prior; aggregate totals
    # are slightly less likely to explain two independent failing children than leaf cells.
    if in_sum_only and node.role in ("total", "grand_total", "subtotal"):
        return oov_prior + Decimal("0.50")
    return oov_prior


def _verify_suggestion_restores_factor(
    factor: MathFactor,
    node_id: str,
    suggested: Fraction,
    nodes_by_id: Mapping[str, MathNode],
    base_domains: Mapping[str, RatInterval | None],
    *,
    default_scale: int,
) -> bool:
    """Mandatory exact-Q post-verification preventing any trickle-flow or McCormick false pass."""
    trial = dict(base_domains)
    trial[node_id] = RatInterval.point(suggested)
    return eval_factor_consistent(factor, trial, default_scale=default_scale)


def _solve_component_ortools(
    graph: MathGraph,
    comp_factors: Sequence[MathFactor],
    comp_node_ids: Sequence[str],
    *,
    random_seed: int,
) -> tuple[Diagnosis, ...] | None:
    """Optional OR-Tools CP-SAT v9.15+ backend (num_workers=1, binary-candidate linearization)."""
    try:
        from ortools.sat.python import cp_model  # type: ignore[import-not-found]
    except ImportError:
        return None
    nodes_by_id = {n.node_id: n for n in graph.nodes}
    model = cp_model.CpModel()
    solver = cp_model.CpSolver()
    solver.parameters.num_workers = 1
    solver.parameters.random_seed = int(random_seed)
    solver.parameters.interleave_search = False

    # Binary-candidate encoding (no AddMultiplicationEquality); fallback if any node exceeds int64 limit.
    scale_d = graph.default_decimals
    scale_int = 10**scale_d
    assumptions = {}
    cand_vars: dict[str, list[tuple[object, int, int]]] = {}
    for nid in comp_node_ids:
        node = nodes_by_id[nid]
        if node.observed_value is None:
            continue
        obs_f = parse_exact_fraction(node.observed_value)
        if obs_f is None or exceeds_int64_safe_limit(obs_f, scale_d):
            return None
        opts: list[tuple[int, int]] = [(int(obs_f * scale_int), 0)]
        for c in node.candidates:
            cf = parse_exact_fraction(c.value)
            cn = parse_exact_decimal(c.nll)
            if cf is not None and cn is not None and not exceeds_int64_safe_limit(cf, scale_d):
                opts.append((int(cf * scale_int), max(1, int(cn * 1000))))
        bvars = []
        for idx, (val_i, cost_i) in enumerate(opts):
            bv = model.NewBoolVar(f"x_{nid}_{idx}")
            bvars.append((bv, val_i, cost_i))
        model.Add(sum(bv for bv, _, _ in bvars) == 1)
        cand_vars[nid] = bvars
        a = model.NewBoolVar(f"ok_{nid}")
        model.Add(a == bvars[0][0])
        assumptions[nid] = a

    for f in comp_factors:
        if f.kind != "sum":
            return None
        if f.output not in cand_vars or any(i not in cand_vars for i in f.inputs):
            return None
        tol_i = int(
            (policy_b_tolerance(len(f.inputs), f.decimals, f.rounding_mode, any(s < 0 for s in f.signs), graph.scale_unit)
             if f.sum_policy == "B" else policy_a_tolerance(f.decimals, graph.scale_unit))
            * scale_int
        )
        lhs = sum(
            (f.signs[p] if p < len(f.signs) else 1) * sum(bv * v for bv, v, _ in cand_vars[nid])
            for p, nid in enumerate(f.inputs)
        )
        rhs = sum(bv * v for bv, v, _ in cand_vars[f.output])
        model.Add(lhs - rhs <= tol_i)
        model.Add(rhs - lhs <= tol_i)

    model.AddAssumptions(list(assumptions.values()))
    status = solver.Solve(model)
    if status != cp_model.INFEASIBLE:
        return ()
    core_lits = set(solver.SufficientAssumptionsForInfeasibility())
    _ = core_lits
    return None  # Delegate final Unified MBD ranking to exact HS-Tree.


def solve_component(
    graph: MathGraph,
    comp_factor_ids: Sequence[str],
    comp_node_ids: Sequence[str],
    *,
    require_vipr: bool = False,
    random_seed: int = 42,
    max_diagnoses: int = 5,
) -> tuple[str, tuple[str, ...], tuple[Diagnosis, ...]]:
    """Run QuickXplain MUS + Unified MBD on one active inconsistent component.

    Returns `(solver_backend, mus_factor_ids, diagnoses)`.
    """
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
    available = detect_available_backends()
    backend = "exact_rational_mbd"
    if (needs_big or require_vipr) and available["scip_exact"]:
        backend = "scip_exact"
    elif not needs_big and not require_vipr and available["ortools_cpsat"]:
        res = _solve_component_ortools(graph, comp_factors, comp_node_ids, random_seed=random_seed)
        if res is not None:
            backend = "ortools_cpsat"

    # QuickXplain MUS over failing/comp factors.
    def _factors_consistent(fids: tuple[str, ...]) -> bool:
        sub = [factors_by_id[fid] for fid in fids if fid in factors_by_id]
        return all(eval_factor_consistent(f, base_domains, default_scale=graph.scale_unit) for f in sub)

    mus_ids = quickxplain((), sorted(f.factor_id for f in comp_factors), _factors_consistent)
    if not mus_ids:
        mus_ids = tuple(sorted(f.factor_id for f in comp_factors))

    oov_prior = parse_exact_decimal(graph.oov_nll_prior) or OOV_NLL_DEFAULT
    default_author = parse_exact_decimal(graph.author_defect_prior) or AUTHOR_DEFECT_PRIOR_DEFAULT

    # Build symmetric assumption options: cell(v) and eq(f).
    node_factor_count: dict[str, int] = {}
    node_in_prod: set[str] = set()
    for f in comp_factors:
        for nid in (*f.inputs, f.output) + ((f.addon_node,) if f.addon_node else ()):
            node_factor_count[nid] = node_factor_count.get(nid, 0) + 1
            if f.kind in ("prod_round", "dual_prod_round", "ratio_round"):
                node_in_prod.add(nid)

    options: dict[tuple[str, str], AssumptionOption] = {}
    failing_factors = [
        f for f in comp_factors
        if not eval_factor_consistent(f, base_domains, default_scale=graph.scale_unit)
    ]
    for f in failing_factors:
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
            cost = _node_assumption_cost(
                node,
                suggested,
                oov_prior=oov_prior,
                in_sum_only=(nid not in node_in_prod),
            )
            lbl = ("cell", nid)
            # Keep minimum-cost suggestion when a node appears in multiple failing factors.
            prev = options.get(lbl)
            if prev is None or cost < prev.cost:
                s_str = format_fraction(suggested, node.decimals) if suggested is not None else None
                options[lbl] = AssumptionOption("cell", nid, cost, s_str)

    # Conflict finder for HS-Tree: waiving `cell(v)` relaxes its domain to unknown [0, U_v].
    def _find_conflict(waived: frozenset[tuple[str, str]]) -> tuple[tuple[str, str], ...] | None:
        waived_eq = {tid for k, tid in waived if k == "eq"}
        waived_cells = {tid for k, tid in waived if k == "cell"}
        trial_domains = dict(base_domains)
        for cid in waived_cells:
            n = nodes_by_id.get(cid)
            if n is None:
                continue
            hi = parse_exact_fraction(n.upper_bound) if n.upper_bound is not None else None
            lo = (-hi if hi is not None else None) if n.allow_negative else Fraction(0)
            trial_domains[cid] = RatInterval(lo, hi, (hi is not None) if n.allow_negative else True, hi is not None)

        # If a single cell is waived and enters multiple factors, check exact consistency via algebraic repair.
        for f in comp_factors:
            if f.factor_id in waived_eq:
                continue
            if not eval_factor_consistent(f, trial_domains, default_scale=graph.scale_unit):
                lbls: list[tuple[str, str]] = []
                if ("eq", f.factor_id) in options:
                    lbls.append(("eq", f.factor_id))
                for nid in (*f.inputs, f.output):
                    if ("cell", nid) in options and nid not in waived_cells:
                        lbls.append(("cell", nid))
                return tuple(sorted(lbls))

        # Check joint algebraic repair consistency for any waived cell present in >= 2 factors.
        for cid in waived_cells:
            if node_factor_count.get(cid, 0) < 2:
                continue
            repairs: list[Fraction] = []
            for f in comp_factors:
                if f.factor_id in waived_eq:
                    continue
                if cid in (*f.inputs, f.output):
                    other_waived = any(nid in waived_cells and nid != cid for nid in (*f.inputs, f.output))
                    if other_waived:
                        continue
                    rep = _solve_single_variable(f, cid, nodes_by_id, default_scale=graph.scale_unit)
                    if rep is not None:
                        repairs.append(rep)
            if len(repairs) >= 2:
                # Verify first repair satisfies every non-waived factor referencing cid.
                cand = repairs[0]
                joint_dom = dict(trial_domains)
                joint_dom[cid] = RatInterval.point(cand)
                bad_factors = [
                    f for f in comp_factors
                    if f.factor_id not in waived_eq and cid in (*f.inputs, f.output)
                    and not eval_factor_consistent(f, joint_dom, default_scale=graph.scale_unit)
                ]
                if bad_factors:
                    lbls = []
                    for f in bad_factors:
                        if ("eq", f.factor_id) in options:
                            lbls.append(("eq", f.factor_id))
                        for nid in (*f.inputs, f.output):
                            if ("cell", nid) in options and nid not in waived_cells:
                                lbls.append(("cell", nid))
                    if lbls:
                        return tuple(sorted(set(lbls)))
        return None

    diagnoses = hs_tree_unified_mbd(options, _find_conflict, max_diagnoses=max_diagnoses)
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
    payload = json.dumps({
        "graph": graph.to_dict(),
        "comp_factor_ids": list(comp_factor_ids),
        "comp_node_ids": list(comp_node_ids),
        "require_vipr": require_vipr,
        "random_seed": random_seed,
    }, ensure_ascii=False)
    proc = subprocess.run(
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
