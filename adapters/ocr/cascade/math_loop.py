"""Iterative VoI-guided Level 3 math verification loop emitting non-mutating overlays."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from adapters.ocr.cascade.batch_dispatcher import reconcile_wallet_outcome, resolve_paid_usd8
from adapters.ocr.cascade.cascade import CascadeDecision, CascadePolicy
from adapters.ocr.verifier import (
    MathAuditReport,
    MathGraph,
    OverlayRecord,
    build_overlay_record,
    verify_math_graph,
)
from adapters.ocr.verifier.rational import parse_exact_fraction


@dataclass(frozen=True)
class MathVerificationLoopReport:
    """Result of iterative VoI-guided L3 verification loop (L1 observed_value never mutated)."""

    initial_audit: MathAuditReport
    final_audit: MathAuditReport
    overlays: tuple[OverlayRecord, ...]
    probes_sent: int
    observed_mutated: bool = False
    max_retries: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "initial_status": self.initial_audit.overall_status,
            "final_status": self.final_audit.overall_status,
            "probes_sent": self.probes_sent,
            "observed_mutated": False,
            "max_retries": 0,
            "overlays": [o.to_dict() for o in self.overlays],
            "final_audit": self.final_audit.to_dict(),
        }


def run_math_verification_loop(
    executor: Any,
    graph: MathGraph,
    *,
    bundles_by_node: dict[str, Any],
    policy: CascadePolicy,
    max_probes: int = 8,
    use_subprocess_worker: bool = False,
) -> MathVerificationLoopReport:
    """Iteratively probe top VoI nodes via Blind-First L3 and emit non-mutating overlays."""
    initial = verify_math_graph(graph, use_subprocess_worker=use_subprocess_worker)
    if not policy.agent_grant or initial.overall_status in ("verified_exact", "rounding_policy_gap"):
        return MathVerificationLoopReport(initial, initial, (), 0)
    if executor.identity_monitor is not None and executor.identity_monitor.quarantined:
        return MathVerificationLoopReport(initial, initial, (), 0)
    route = policy.preferred_agent
    if route not in executor.agents and not (executor.facade is not None and policy.agent_grant):
        return MathVerificationLoopReport(initial, initial, (), 0)

    nodes_by_id = {n.node_id: n for n in graph.nodes}
    overlays: list[OverlayRecord] = []
    probes_sent = 0
    for probe in initial.l3_probe_queue[:max_probes]:
        bundle, node = bundles_by_node.get(probe.node_id), nodes_by_id.get(probe.node_id)
        if bundle is None or node is None:
            continue
        rkey = f"math:{graph.graph_id}:{probe.node_id}"
        if executor.wallet is not None and not executor.wallet.reserve(
            rkey, executor.default_call_cost_usd8, pool="primary"
        ):
            break
        probes_sent += 1
        r_status, _r_ms, meta, _r_gaps = executor._dispatch_bundle(bundle, route, policy=policy)
        meta = meta or {}
        reconcile_wallet_outcome(
            executor.wallet,
            rkey,
            r_status,
            paid_usd8=resolve_paid_usd8(meta, executor.default_call_cost_usd8),
            reason_prefix="math_probe_failed",
        )
        ans = meta.get("answer") if r_status == "OK" else None
        slots = ans.get("slots") if isinstance(ans, dict) else None
        if r_status != "OK" or not isinstance(slots, list) or not slots:
            continue
        outcome = executor._try_arbitrate(
            CascadeDecision(probe.node_id, "escalate_agent", "math_voi_probe", 0.0, route, bundle),
            slots[0],
            route,
            arithmetic_status="mismatch",
            equation_addresses=(node.address,),
            policy=policy,
        )
        verified_str = str(outcome.value_decimal) if outcome.value_decimal is not None else None
        obs_f, ver_f = parse_exact_fraction(node.observed_value), parse_exact_fraction(verified_str)
        differs_from_l1 = obs_f is not None and ver_f is not None and obs_f != ver_f
        status = (
            "ocr_error_confirmed"
            if (outcome.action in ("accept_verified", "accept_verbatim") and differs_from_l1)
            else ("source_arithmetic_defect" if outcome.source_arithmetic_mismatch else "unresolved_conflict")
        )
        overlays.append(
            build_overlay_record(
                node_id=probe.node_id,
                address=node.address,
                observed_value=node.observed_value,
                verified_value=verified_str,
                status=status,
                layer="lib_ir_overlay",
                requires_visual_proof=(status == "source_arithmetic_defect"),
            )
        )
        if status in ("ocr_error_confirmed", "source_arithmetic_defect"):
            break

    final = verify_math_graph(graph, use_subprocess_worker=use_subprocess_worker, l3_overlays=overlays)
    return MathVerificationLoopReport(initial, final, tuple(overlays), probes_sent)


__all__ = ["MathVerificationLoopReport", "run_math_verification_loop"]
