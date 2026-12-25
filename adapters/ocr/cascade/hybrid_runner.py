"""Hybrid cascade executor dispatching only disputed tails to Blind-First VLM/CLI adapters."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from adapters.ocr.cascade.cascade import (
    CascadeDecision,
    CascadePolicy,
    CascadeReport,
    CascadeRouter,
    DocumentCascadeReport,
)
from adapters.ocr.cascade.routing import DisputedRegion, ReconciliationOutcome, reconcile_blind_reading
from adapters.ocr.engines.registry import AgentAdapter, EngineRegistry, EngineResult
from adapters.ocr.verifier import (
    MathAuditReport,
    MathGraph,
    OverlayRecord,
    build_overlay_record,
    verify_math_graph,
)
from adapters.providers.billing import USD8Wallet
from adapters.providers.identity_monitor import RouteIdentityMonitor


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


@dataclass(frozen=True)
class AgentAttemptRecord:
    target_id: str
    route: str
    status: str
    bundle_id: str | None
    latency_ms: int
    answer: dict[str, Any] | None = None
    gaps: tuple[str, ...] = ()
    reconciliation: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_id": self.target_id,
            "route": self.route,
            "status": self.status,
            "bundle_id": self.bundle_id,
            "latency_ms": self.latency_ms,
            "answer": self.answer,
            "gaps": list(self.gaps),
            "reconciliation": self.reconciliation,
        }


@dataclass(frozen=True)
class HybridExecutionReport:
    cascade: CascadeReport
    decisions: tuple[CascadeDecision, ...]
    attempts: tuple[AgentAttemptRecord, ...] = field(default_factory=tuple)
    escalations_sent: int = 0
    escalations_resolved: int = 0
    escalations_failed: int = 0
    wallet_summary: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "scheme": self.cascade.scheme,
            "page_status": self.cascade.page_status,
            "threshold": round(self.cascade.threshold, 4),
            "escalations_sent": self.escalations_sent,
            "escalations_resolved": self.escalations_resolved,
            "escalations_failed": self.escalations_failed,
            "attempts": [a.to_dict() for a in self.attempts],
            "decisions": [d.to_dict() for d in self.decisions],
            "gaps": list(self.cascade.gaps),
            "wallet_summary": self.wallet_summary,
        }


class HybridCascadeExecutor:
    """Runs CascadeRouter with max_retries=0, USD8Wallet reservation, and quarantine gating."""

    max_retries = 0

    def __init__(
        self,
        *,
        router: CascadeRouter | None = None,
        agents: dict[str, AgentAdapter] | None = None,
        arbitration_agents: dict[str, AgentAdapter] | None = None,
        wallet: USD8Wallet | None = None,
        identity_monitor: RouteIdentityMonitor | None = None,
        default_call_cost_usd8: int = 13_000,
        arbitration_call_cost_usd8: int = 178_000,
        max_agent_calls_per_page: int = 16,
    ) -> None:
        self.router = router or CascadeRouter()
        self.agents = dict(agents or {})
        self.arbitration_agents = dict(arbitration_agents or {})
        self.wallet = wallet
        self.identity_monitor = identity_monitor
        self.default_call_cost_usd8 = default_call_cost_usd8
        self.arbitration_call_cost_usd8 = arbitration_call_cost_usd8
        self.max_agent_calls_per_page = max_agent_calls_per_page

    def _try_arbitrate(
        self,
        dec: CascadeDecision,
        primary_slot: dict[str, Any],
        primary_route: str,
        *,
        arithmetic_status: str | None,
        equation_addresses: tuple[dict[str, Any], ...],
    ) -> ReconciliationOutcome:
        l1_cands = dec.bundle.candidates if dec.bundle is not None else ()
        addr = dec.bundle.address if dec.bundle is not None else {}
        base = reconcile_blind_reading(
            primary_slot,
            l1_candidates=l1_cands,
            address=addr,
            arithmetic_status=arithmetic_status,
            equation_addresses=equation_addresses,
        )
        if not base.needs_arbitration:
            return base
        arb_route = next((r for r in self.arbitration_agents if r != primary_route), None)
        if arb_route is None or dec.bundle is None:
            return base
        if self.wallet is not None and not self.wallet.reserve(
            f"arb:{dec.target_id}:{arb_route}", self.arbitration_call_cost_usd8, pool="arbitration"
        ):
            return base
        arb_res = self.arbitration_agents[arb_route].run_bundle(dec.bundle)
        if arb_res.status == "TIMEOUT" and self.wallet is not None:
            self.wallet.freeze(f"arb:{dec.target_id}:{arb_route}", reason="unknown_outcome")
            return base
        if arb_res.status != "OK" or not arb_res.observations:
            return base
        if self.wallet is not None:
            self.wallet.settle(f"arb:{dec.target_id}:{arb_route}", self.arbitration_call_cost_usd8)
        arb_ans = arb_res.observations[0].get("answer") or {}
        arb_slots = arb_ans.get("slots") if isinstance(arb_ans, dict) else None
        if not isinstance(arb_slots, list) or not arb_slots:
            return base
        return reconcile_blind_reading(
            primary_slot,
            l1_candidates=l1_cands,
            address=addr,
            arithmetic_status=arithmetic_status,
            equation_addresses=equation_addresses,
            arbiter_slot_result=arb_slots[0],
        )

    def execute_page(
        self,
        records,
        *,
        page_image=None,
        policy: CascadePolicy,
        registry: EngineRegistry | None = None,
        document_footnotes: tuple[str, ...] = (),
        table_headers: dict[int, str] | None = None,
        address_base: dict[str, Any] | None = None,
        critic_scores: dict[int, float] | None = None,
        arithmetic_by_target: dict[str, str] | None = None,
        equation_addresses_by_target: dict[str, tuple[dict[str, Any], ...]] | None = None,
    ) -> HybridExecutionReport:
        cascade = self.router.route_page(
            records,
            page_image=page_image,
            policy=policy,
            registry=registry,
            document_footnotes=document_footnotes,
            table_headers=table_headers,
            address_base=address_base,
            critic_scores=critic_scores,
        )
        final_decisions: list[CascadeDecision] = []
        attempts: list[AgentAttemptRecord] = []
        sent = 0
        resolved = 0
        failed = 0

        for dec in cascade.decisions:
            if dec.action != "escalate_agent":
                final_decisions.append(dec)
                continue
            if self.identity_monitor is not None and self.identity_monitor.quarantined:
                failed += 1
                final_decisions.append(
                    CascadeDecision(
                        dec.target_id, "gap", "route_quarantined", dec.confidence,
                        engine_used=dec.engine_used, bundle=dec.bundle,
                        gaps=dec.gaps + ("route_quarantined",),
                    )
                )
                continue
            if sent >= self.max_agent_calls_per_page:
                failed += 1
                final_decisions.append(
                    CascadeDecision(
                        dec.target_id, "gap", "page_agent_quota_exceeded", dec.confidence,
                        engine_used=dec.engine_used, bundle=dec.bundle,
                        gaps=dec.gaps + ("page_agent_quota_exceeded",),
                    )
                )
                continue
            route = dec.engine_used or policy.preferred_agent
            adapter = self.agents.get(route)
            if adapter is None or dec.bundle is None:
                gap = "agent_adapter_missing" if adapter is None else "missing_evidence_bundle"
                failed += 1
                final_decisions.append(
                    CascadeDecision(
                        dec.target_id, "gap", gap, dec.confidence,
                        engine_used=route, bundle=dec.bundle, gaps=dec.gaps + (gap,),
                    )
                )
                continue

            reserve_key = f"pri:{dec.target_id}:{dec.bundle.bundle_id}"
            if self.wallet is not None and not self.wallet.reserve(
                reserve_key, self.default_call_cost_usd8, pool="primary"
            ):
                failed += 1
                final_decisions.append(
                    CascadeDecision(
                        dec.target_id, "gap", "usd8_budget_exceeded", dec.confidence,
                        engine_used=route, bundle=dec.bundle,
                        gaps=dec.gaps + ("usd8_budget_exceeded",),
                    )
                )
                continue

            sent += 1
            res: EngineResult = adapter.run_bundle(dec.bundle)
            meta = res.observations[0] if res.observations else {}
            answer = meta.get("answer") if res.status == "OK" else None

            if self.wallet is not None:
                if res.status == "TIMEOUT":
                    self.wallet.freeze(reserve_key, reason="unknown_outcome")
                elif res.status == "OK":
                    actual = meta.get("actual_usd8")
                    paid = actual if type(actual) is int and actual >= 0 else self.default_call_cost_usd8
                    self.wallet.settle(reserve_key, min(paid, self.default_call_cost_usd8))

            if self.identity_monitor is not None and res.status in ("OK", "MODEL_MISMATCH", "MODEL_UNVERIFIED"):
                self.identity_monitor.observe_reported_model(meta.get("reported_model"))

            recon_dict: dict[str, Any] | None = None
            if res.status == "OK" and isinstance(answer, dict) and isinstance(answer.get("slots"), list) and answer["slots"]:
                outcome = self._try_arbitrate(
                    dec,
                    answer["slots"][0],
                    route,
                    arithmetic_status=(arithmetic_by_target or {}).get(dec.target_id),
                    equation_addresses=(equation_addresses_by_target or {}).get(dec.target_id, ()),
                )
                recon_dict = {
                    "action": outcome.action,
                    "reason": outcome.reason,
                    "state_4": outcome.state_4,
                    "raw_lexeme": outcome.raw_lexeme,
                    "value_decimal": str(outcome.value_decimal) if outcome.value_decimal is not None else None,
                    "source_arithmetic_mismatch": outcome.source_arithmetic_mismatch,
                    "equation_addresses": list(outcome.equation_addresses),
                }

            attempts.append(
                AgentAttemptRecord(
                    target_id=dec.target_id, route=route, status=res.status,
                    bundle_id=dec.bundle.bundle_id, latency_ms=res.elapsed_ms,
                    answer=answer, gaps=res.gaps, reconciliation=recon_dict,
                )
            )
            if res.status == "OK" and (recon_dict is None or recon_dict["action"] != "gap"):
                resolved += 1
                final_decisions.append(
                    CascadeDecision(
                        dec.target_id, "escalate_agent",
                        recon_dict["reason"] if recon_dict else "agent_resolved",
                        dec.confidence, engine_used=route, bundle=dec.bundle, gaps=dec.gaps,
                    )
                )
            else:
                failed += 1
                gap_reason = (
                    recon_dict["reason"]
                    if recon_dict is not None and recon_dict["action"] == "gap"
                    else res.status.lower()
                )
                final_decisions.append(
                    CascadeDecision(
                        dec.target_id, "gap", gap_reason, dec.confidence,
                        engine_used=route, bundle=dec.bundle,
                        gaps=dec.gaps + res.gaps + ((gap_reason,) if gap_reason not in res.gaps else ()),
                    )
                )

        return HybridExecutionReport(
            cascade=cascade,
            decisions=tuple(final_decisions),
            attempts=tuple(attempts),
            escalations_sent=sent,
            escalations_resolved=resolved,
            escalations_failed=failed,
            wallet_summary=self.wallet.summary() if self.wallet is not None else None,
        )

    def execute_document(
        self,
        regions: list[DisputedRegion],
        *,
        policy: CascadePolicy,
        wallet: USD8Wallet | None = None,
    ) -> DocumentCascadeReport:
        """Plan global 2-Pass VoI-MCKP (or ADP-HT streaming) routing across a document."""
        active_wallet = wallet if wallet is not None else self.wallet
        return self.router.route_document(regions, policy=policy, wallet=active_wallet)

    def execute_math_verification_loop(
        self,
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
        if self.identity_monitor is not None and self.identity_monitor.quarantined:
            return MathVerificationLoopReport(initial, initial, (), 0)
        route = policy.preferred_agent
        adapter = self.agents.get(route)
        if adapter is None:
            return MathVerificationLoopReport(initial, initial, (), 0)

        nodes_by_id = {n.node_id: n for n in graph.nodes}
        overlays: list[OverlayRecord] = []
        probes_sent = 0
        for probe in initial.l3_probe_queue[:max_probes]:
            bundle = bundles_by_node.get(probe.node_id)
            node = nodes_by_id.get(probe.node_id)
            if bundle is None or node is None:
                continue
            rkey = f"math:{graph.graph_id}:{probe.node_id}"
            if self.wallet is not None and not self.wallet.reserve(rkey, self.default_call_cost_usd8, pool="primary"):
                break
            probes_sent += 1
            res = adapter.run_bundle(bundle)
            meta = res.observations[0] if res.observations else {}
            if self.wallet is not None:
                if res.status == "TIMEOUT":
                    self.wallet.freeze(rkey, reason="unknown_outcome")
                elif res.status == "OK":
                    actual = meta.get("actual_usd8")
                    paid = actual if type(actual) is int and actual >= 0 else self.default_call_cost_usd8
                    self.wallet.settle(rkey, min(paid, self.default_call_cost_usd8))
            if self.identity_monitor is not None and res.status in ("OK", "MODEL_MISMATCH", "MODEL_UNVERIFIED"):
                self.identity_monitor.observe_reported_model(meta.get("reported_model"))
            ans = meta.get("answer") if res.status == "OK" else None
            slots = ans.get("slots") if isinstance(ans, dict) else None
            if res.status != "OK" or not isinstance(slots, list) or not slots:
                continue
            outcome = self._try_arbitrate(
                CascadeDecision(probe.node_id, "escalate_agent", "math_voi_probe", 0.0, route, bundle),
                slots[0],
                route,
                arithmetic_status="mismatch",
                equation_addresses=(node.address,),
            )
            verified_str = str(outcome.value_decimal) if outcome.value_decimal is not None else None
            from adapters.ocr.verifier.rational import parse_exact_fraction
            obs_f = parse_exact_fraction(node.observed_value)
            ver_f = parse_exact_fraction(verified_str)
            differs_from_l1 = obs_f is not None and ver_f is not None and obs_f != ver_f
            if outcome.action in ("accept_verified", "accept_verbatim") and differs_from_l1:
                status = "ocr_error_confirmed"
            elif outcome.source_arithmetic_mismatch:
                status = "source_arithmetic_defect"
            else:
                status = "unresolved_conflict"
            overlays.append(build_overlay_record(
                node_id=probe.node_id,
                address=node.address,
                observed_value=node.observed_value,
                verified_value=verified_str,
                status=status,
                layer="lib_ir_overlay",
                requires_visual_proof=(status == "source_arithmetic_defect"),
            ))
            if status in ("ocr_error_confirmed", "source_arithmetic_defect"):
                break

        final = verify_math_graph(
            graph,
            use_subprocess_worker=use_subprocess_worker,
            l3_overlays=overlays,
        )
        return MathVerificationLoopReport(initial, final, tuple(overlays), probes_sent)
