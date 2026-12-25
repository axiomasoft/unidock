"""4-level deterministic hybrid verifier orchestrator (Level 0 -> Level 1 -> Level 2 -> Level 3)."""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal

from adapters.ocr.verifier.hc4 import run_hc4
from adapters.ocr.verifier.models import (
    Diagnosis,
    MathAuditReport,
    MathGraph,
    NodeFinding,
    OverlayRecord,
    format_fraction,
    parse_exact_decimal,
    parse_exact_fraction,
)
from adapters.ocr.verifier.prefilter import run_prefilter
from adapters.ocr.verifier.solver_worker import run_level2_subprocess, solve_component
from adapters.ocr.verifier.voi import build_overlay_record, rank_voi_probes


def verify_math_graph(
    graph: MathGraph,
    *,
    use_subprocess_worker: bool = False,
    require_vipr: bool = False,
    random_seed: int = 42,
    max_diagnoses: int = 5,
    l3_overlays: Sequence[OverlayRecord] = (),
) -> MathAuditReport:
    """Run Levels 0-3 over a `MathGraph` without mutating any observed value or boosting confidence."""
    anomalies = run_prefilter(graph)
    hc4 = run_hc4(graph)
    nodes_by_id = {n.node_id: n for n in graph.nodes}
    overlays = list(l3_overlays)
    overlay_by_node = {o.node_id: o for o in overlays}

    solver_backend = "hc4_only"
    tagged_diagnoses: list[tuple[int, Diagnosis]] = []
    peak_rss_kib: int | None = None
    updated_components = []
    comp_idx = 0

    for comp in hc4.components:
        if comp.status != "active_inconsistent":
            updated_components.append(comp)
            continue
        if use_subprocess_worker:
            backend, mus_ids, diags, rss = run_level2_subprocess(
                graph,
                comp.factor_ids,
                comp.node_ids,
                require_vipr=require_vipr,
                random_seed=random_seed,
            )
            peak_rss_kib = max(peak_rss_kib or 0, rss)
        else:
            backend, mus_ids, diags = solve_component(
                graph,
                comp.factor_ids,
                comp.node_ids,
                require_vipr=require_vipr,
                random_seed=random_seed,
                max_diagnoses=max_diagnoses,
            )
        if solver_backend == "hc4_only" or backend == "scip_exact":
            solver_backend = backend
        for d in diags:
            tagged_diagnoses.append((comp_idx, d))
        comp_idx += 1
        updated_components.append(
            type(comp)(
                component_id=comp.component_id,
                status=comp.status,
                node_ids=comp.node_ids,
                factor_ids=comp.factor_ids,
                mus_factors=mus_ids,
            )
        )

    # Interleave diagnoses across active components by per-component rank, then cost.
    tagged_diagnoses.sort(
        key=lambda item: (item[1].rank, parse_exact_decimal(item[1].total_cost) or Decimal("0"), item[0])
    )
    ranked_diagnoses: list[Diagnosis] = []
    top_per_component: list[Diagnosis] = []
    for idx, (_, d) in enumerate(tagged_diagnoses, start=1):
        rd = Diagnosis(rank=idx, assumptions=d.assumptions, total_cost=d.total_cost, posterior_weight=d.posterior_weight)
        ranked_diagnoses.append(rd)
        if d.rank == 1:
            top_per_component.append(rd)

    l3_probes = rank_voi_probes(graph, ranked_diagnoses)

    # Build per-node formal findings strictly adhering to the 6 formal statuses.
    findings: list[NodeFinding] = []
    status_by_node: dict[str, tuple[str, str | None, str]] = {}

    for comp in updated_components:
        if comp.status == "rounding_policy_gap":
            for nid in comp.node_ids:
                status_by_node.setdefault(nid, ("rounding_policy_gap", None, "satisfiable under Policy B"))
        elif comp.status == "active_inconsistent":
            for nid in comp.node_ids:
                status_by_node[nid] = ("unresolved_conflict", None, "active inconsistent component")

    for diag in top_per_component:
        for assump in diag.assumptions:
            if assump.kind == "cell" and assump.target_id in nodes_by_id:
                ovl = overlay_by_node.get(assump.target_id)
                if ovl is not None and ovl.status in ("ocr_error_confirmed", "source_arithmetic_defect"):
                    status_by_node[assump.target_id] = (
                        ovl.status,
                        ovl.verified_value,
                        "confirmed via L3 Blind-First overlay",
                    )
                else:
                    status_by_node[assump.target_id] = (
                        "unresolved_conflict",
                        assump.suggested_value,
                        f"top MBD hypothesis (cost={assump.cost})",
                    )

    for ovl in overlays:
        if ovl.node_id in nodes_by_id:
            status_by_node[ovl.node_id] = (ovl.status, ovl.verified_value, f"overlay:{ovl.layer}")

    for anom in anomalies:
        for nid in anom.node_ids:
            if nid not in status_by_node:
                status_by_node[nid] = ("structural_anomaly_suspected", None, anom.code)

    for node in graph.nodes:
        st, exp_str, detail = status_by_node.get(node.node_id, ("verified_exact", None, "consistent"))
        if node.node_id in hc4.requires_audit_nodes and st == "verified_exact":
            st = "unresolved_conflict"
            detail = "gap requires visual audit"
        obs_f = parse_exact_fraction(node.observed_value)
        exp_f = parse_exact_fraction(exp_str)
        delta_str = format_fraction(obs_f - exp_f, node.decimals) if (obs_f is not None and exp_f is not None) else None
        findings.append(NodeFinding(
            node_id=node.node_id,
            address=dict(node.address),
            status=st,
            observed_value=node.observed_value,
            expected_value=exp_str,
            delta=delta_str,
            applied_to_observed=False,
            requires_visual_proof=(st == "source_arithmetic_defect"),
            detail=detail,
        ))

    # Determine overall formal status (fail-closed precedence).
    all_statuses = {f.status for f in findings}
    if "source_arithmetic_defect" in all_statuses:
        overall = "source_arithmetic_defect"
    elif "ocr_error_confirmed" in all_statuses:
        overall = "ocr_error_confirmed"
    elif any(c.status == "active_inconsistent" for c in updated_components) or "unresolved_conflict" in all_statuses:
        overall = "unresolved_conflict"
    elif anomalies:
        overall = "structural_anomaly_suspected"
    elif any(c.status == "rounding_policy_gap" for c in updated_components):
        overall = "rounding_policy_gap"
    else:
        overall = "verified_exact"

    return MathAuditReport(
        graph_id=graph.graph_id,
        solver_backend=solver_backend,
        overall_status=overall,
        prefilter_anomalies=anomalies,
        components=tuple(updated_components),
        node_findings=tuple(findings),
        diagnoses=tuple(ranked_diagnoses),
        l3_probe_queue=l3_probes,
        overlays=tuple(overlays),
        num_workers=1,
        random_seed=int(random_seed),
        confidence_boost_applied=False,
        observed_mutated=False,
        peak_rss_kib=peak_rss_kib,
    )


__all__ = ["build_overlay_record", "verify_math_graph"]
