"""Level 2 solver backend detection, process RSS probe, and fail-closed CP-SAT / SCIP adapters."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import importlib.util
from pathlib import Path
import resource
from typing import Any

from adapters.ocr.verifier.models import (
    MathFactor,
    MathGraph,
    parse_exact_decimal,
    parse_exact_fraction,
    policy_a_tolerance,
    policy_b_tolerance,
)
from adapters.ocr.verifier.rational import exceeds_int64_safe_limit


@dataclass(frozen=True)
class CpsatPrecheckResult:
    """Structured result from OR-Tools CP-SAT binary-candidate precheck."""

    status: str  # "feasible" | "infeasible"
    core_node_ids: tuple[str, ...]


def detect_available_backends() -> dict[str, bool]:
    """Report actually implemented & importable Level 2 solver backends (never advertise stubs)."""
    return {
        "ortools_cpsat": importlib.util.find_spec("ortools") is not None,
        "scip_exact": False,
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


def _encode_cpsat_nodes(
    model: Any,
    graph: MathGraph,
    comp_node_ids: Sequence[str],
) -> tuple[dict[str, list[tuple[Any, int, int]]], dict[str, Any], dict[int, str]] | None:
    nodes_by_id = {n.node_id: n for n in graph.nodes}
    scale_d = graph.default_decimals
    scale_int = 10**scale_d
    cand_vars: dict[str, list[tuple[Any, int, int]]] = {}
    assumptions: dict[str, Any] = {}
    idx_to_nid: dict[int, str] = {}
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
        bvars = [(model.NewBoolVar(f"x_{nid}_{idx}"), val_i, cost_i) for idx, (val_i, cost_i) in enumerate(opts)]
        model.Add(sum(bv for bv, _, _ in bvars) == 1)
        cand_vars[nid] = bvars
        a = model.NewBoolVar(f"ok_{nid}")
        model.Add(a == bvars[0][0])
        assumptions[nid] = a
        if hasattr(a, "Index"):
            idx_to_nid[int(a.Index())] = nid
    return cand_vars, assumptions, idx_to_nid


def _solve_component_ortools(
    graph: MathGraph,
    comp_factors: Sequence[MathFactor],
    comp_node_ids: Sequence[str],
    *,
    random_seed: int,
) -> CpsatPrecheckResult | None:
    """Optional OR-Tools CP-SAT v9.15+ backend (num_workers=1, binary-candidate linearization)."""
    try:
        from ortools.sat.python import cp_model  # type: ignore[import-not-found]
    except ImportError:
        return None
    model = cp_model.CpModel()
    solver = cp_model.CpSolver()
    solver.parameters.num_workers = 1
    solver.parameters.random_seed = int(random_seed)
    solver.parameters.interleave_search = False

    encoded = _encode_cpsat_nodes(model, graph, comp_node_ids)
    if encoded is None:
        return None
    cand_vars, assumptions, idx_to_nid = encoded
    scale_int = 10**graph.default_decimals
    for f in comp_factors:
        if f.kind != "sum" or f.output not in cand_vars or any(i not in cand_vars for i in f.inputs):
            return None
        tol_f = (
            policy_b_tolerance(len(f.inputs), f.decimals, f.rounding_mode, any(s < 0 for s in f.signs), graph.scale_unit)
            if f.sum_policy == "B"
            else policy_a_tolerance(f.decimals, graph.scale_unit)
        )
        tol_i = int(tol_f * scale_int)
        lhs = sum(
            (f.signs[p] if p < len(f.signs) else 1) * sum(bv * v for bv, v, _ in cand_vars[nid])
            for p, nid in enumerate(f.inputs)
        )
        rhs = sum(bv * v for bv, v, _ in cand_vars[f.output])
        model.Add(lhs - rhs <= tol_i)
        model.Add(rhs - lhs <= tol_i)

    model.AddAssumptions(list(assumptions.values()))
    status = solver.Solve(model)
    if status == cp_model.INFEASIBLE:
        core_lits = solver.SufficientAssumptionsForInfeasibility()
        core_nodes = tuple(sorted(idx_to_nid[lit] for lit in core_lits if lit in idx_to_nid))
        return CpsatPrecheckResult(status="infeasible", core_node_ids=core_nodes)
    if status in (cp_model.FEASIBLE, cp_model.OPTIMAL):
        return CpsatPrecheckResult(status="feasible", core_node_ids=())
    return None


def select_solver_backend(
    graph: MathGraph,
    comp_factors: Sequence[MathFactor],
    comp_node_ids: Sequence[str],
    *,
    needs_big: bool,
    require_vipr: bool,
    random_seed: int,
) -> tuple[str, CpsatPrecheckResult | None]:
    """Select an implemented backend or fail closed when unimplemented `scip_exact` is required."""
    if require_vipr:
        raise NotImplementedError("scip_exact_backend_not_implemented")
    available = detect_available_backends()
    if not needs_big and available["ortools_cpsat"]:
        cpsat = _solve_component_ortools(graph, comp_factors, comp_node_ids, random_seed=random_seed)
        if cpsat is not None:
            return "ortools_cpsat", cpsat
    return "exact_rational_mbd", None


__all__ = [
    "CpsatPrecheckResult",
    "_solve_component_ortools",
    "current_peak_rss_kib",
    "detect_available_backends",
    "select_solver_backend",
]
