"""Hybrid cascade executor dispatching only disputed tails to Blind-First VLM/CLI adapters."""

from __future__ import annotations

from dataclasses import dataclass, field
import io
from typing import Any

from PIL import Image

from adapters.ocr.cascade.cascade import CascadeDecision, CascadePolicy, CascadeReport, CascadeRouter, DocumentCascadeReport
from adapters.ocr.cascade.grc import GrcResult, build_grc_bundles, build_grc_views, evaluate_grc_readings, strip_verbalized_confidence
from adapters.ocr.cascade.routing import DisputedRegion, ReconciliationOutcome, reconcile_blind_reading
from adapters.ocr.engines.registry import AgentAdapter, EngineRegistry, EngineRequest, EngineResult
from adapters.ocr.verifier import MathAuditReport, MathGraph, OverlayRecord, build_overlay_record, verify_math_graph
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
            "initial_status": self.initial_audit.overall_status, "final_status": self.final_audit.overall_status,
            "probes_sent": self.probes_sent, "observed_mutated": False, "max_retries": 0,
            "overlays": [o.to_dict() for o in self.overlays], "final_audit": self.final_audit.to_dict(),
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
    grc: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_id": self.target_id, "route": self.route, "status": self.status,
            "bundle_id": self.bundle_id, "latency_ms": self.latency_ms, "answer": self.answer,
            "gaps": list(self.gaps), "reconciliation": self.reconciliation, "grc": self.grc,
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
            "scheme": self.cascade.scheme, "page_status": self.cascade.page_status,
            "threshold": round(self.cascade.threshold, 4),
            "escalations_sent": self.escalations_sent, "escalations_resolved": self.escalations_resolved,
            "escalations_failed": self.escalations_failed,
            "attempts": [a.to_dict() for a in self.attempts],
            "decisions": [d.to_dict() for d in self.decisions],
            "gaps": list(self.cascade.gaps), "wallet_summary": self.wallet_summary,
        }


def _invoke_bundle(adapter: AgentAdapter, bundle: Any) -> EngineResult:
    slot_map = getattr(bundle, "slot_map", None) or {}
    targets = tuple(slot_map.keys()) if slot_map else ("AA",)
    try:
        return adapter.run_bundle(bundle, targets=targets, response_mode="observation_first")
    except TypeError:
        return adapter.run_bundle(bundle)


class HybridCascadeExecutor:
    """Runs CascadeRouter with max_retries=0, USD8Wallet reservation, GRC batches, and quarantine."""

    max_retries = 0

    def __init__(
        self, *, router: CascadeRouter | None = None, agents: dict[str, AgentAdapter] | None = None,
        arbitration_agents: dict[str, AgentAdapter] | None = None, wallet: USD8Wallet | None = None,
        identity_monitor: RouteIdentityMonitor | None = None, default_call_cost_usd8: int = 13_000,
        arbitration_call_cost_usd8: int = 178_000, max_agent_calls_per_page: int = 16,
        facade: Any = None,
    ) -> None:
        self.router = router or CascadeRouter()
        self.agents = dict(agents or {})
        self.arbitration_agents = dict(arbitration_agents or {})
        self.wallet = wallet
        self.identity_monitor = identity_monitor
        self.default_call_cost_usd8 = default_call_cost_usd8
        self.arbitration_call_cost_usd8 = arbitration_call_cost_usd8
        self.max_agent_calls_per_page = max_agent_calls_per_page
        self.facade = facade

    @classmethod
    def from_tools_config(
        cls,
        config: Any,
        *,
        gpu_available: bool = False,
        gpu_runner: Any = None,
        critic_scorer: Any = None,
        critic_model: Any = None,
        paddle_runner: Any = None,
        wallet: USD8Wallet | None = None,
        identity_monitor: RouteIdentityMonitor | None = None,
        threshold: float = 0.85,
    ) -> tuple["HybridCascadeExecutor", EngineRegistry, CascadePolicy]:
        """Build executor, registry, and policy from ToolsConfig via AgentFacade (zero cli_live)."""
        registry = config.build_registry(
            gpu_available=gpu_available,
            gpu_runner=gpu_runner,
            critic_scorer=critic_scorer,
            critic_model=critic_model,
            paddle_runner=paddle_runner,
        )
        policy = config.build_cascade_policy(gpu_available=gpu_available, threshold=threshold)
        doc_wallet = wallet
        if doc_wallet is None and policy.budget_usd8 is not None:
            doc_wallet = USD8Wallet(policy.budget_usd8)
        facade = config.build_agent_facade(identity_monitor=identity_monitor, wallet=doc_wallet)
        executor = cls(
            agents={},
            wallet=doc_wallet,
            identity_monitor=identity_monitor,
            max_agent_calls_per_page=policy.max_escalations_per_page,
            facade=facade,
        )
        return executor, registry, policy

    def _dispatch_bundle(
        self,
        bundle: Any,
        route: str,
        *,
        policy: CascadePolicy | None = None,
        is_arbitration: bool = False,
    ) -> tuple[str, int, dict[str, Any] | None, tuple[str, ...]]:
        """Unified dispatcher preferring AgentFacade; falls back to injected test adapters."""
        agent_map = self.arbitration_agents if is_arbitration else self.agents
        allow_facade = (self.facade is not None) and (policy is None or policy.agent_grant)
        if allow_facade and route not in agent_map and bundle is not None:
            from adapters.providers import MediaArtifact, SelectionPolicy

            art = MediaArtifact(
                artifact_id=str(bundle.bundle_id),
                address=dict(bundle.address or {}),
                png_bytes=bundle.png_bytes,
                packing_mode=getattr(bundle, "packing_mode", "cell"),
            )
            f_resp = self.facade.execute("cell_transcribe", art, constraints=SelectionPolicy(preferred_profile=route))
            prov = f_resp.provenance
            meta = {
                "reported_model": prov.reported_model if prov is not None else None,
                "answer": f_resp.data if f_resp.ok else None,
                "actual_usd8": (self.arbitration_call_cost_usd8 if is_arbitration else self.default_call_cost_usd8) if f_resp.ok else 0,
            }
            if self.identity_monitor is not None and f_resp.ok and prov is not None:
                self.identity_monitor.observe_reported_model(prov.reported_model)
            status = "OK" if f_resp.ok else str(f_resp.status or "PROVIDER_ERROR").upper()
            return status, (int(prov.latency_ms) if prov is not None else 0), meta, tuple(f_resp.gaps)
        adapter = agent_map.get(route)
        if adapter is not None and bundle is not None:
            res: EngineResult = _invoke_bundle(adapter, bundle)
            meta = res.observations[0] if res.observations else {}
            if self.identity_monitor is not None and res.status in ("OK", "MODEL_MISMATCH", "MODEL_UNVERIFIED"):
                self.identity_monitor.observe_reported_model(meta.get("reported_model"))
            return res.status, res.elapsed_ms, meta, res.gaps
        gap = "agent_adapter_missing" if adapter is None else "missing_evidence_bundle"
        return gap.upper(), 0, None, (gap,)

    def _try_arbitrate(
        self, dec: CascadeDecision, primary_slot: dict[str, Any], primary_route: str, *,
        arithmetic_status: str | None, equation_addresses: tuple[dict[str, Any], ...],
    ) -> ReconciliationOutcome:
        l1_cands = dec.bundle.candidates if dec.bundle is not None else ()
        addr = dec.bundle.address if dec.bundle is not None else {}
        base = reconcile_blind_reading(
            primary_slot, l1_candidates=l1_cands, address=addr,
            arithmetic_status=arithmetic_status, equation_addresses=equation_addresses,
        )
        if not base.needs_arbitration:
            return base
        arb_route = next((r for r in self.arbitration_agents if r != primary_route), None)
        if arb_route is None or dec.bundle is None:
            return base
        if self.wallet is not None and not self.wallet.reserve(f"arb:{dec.target_id}:{arb_route}", self.arbitration_call_cost_usd8, pool="arbitration"):
            return base
        arb_res_status, _arb_ms, arb_meta, _arb_gaps = self._dispatch_bundle(dec.bundle, arb_route, is_arbitration=True)
        arb_meta = arb_meta or {}
        if arb_res_status == "TIMEOUT" and self.wallet is not None:
            self.wallet.freeze(f"arb:{dec.target_id}:{arb_route}", reason="unknown_outcome")
            return base
        if arb_res_status != "OK" or not arb_meta:
            return base
        if self.wallet is not None:
            self.wallet.settle(f"arb:{dec.target_id}:{arb_route}", self.arbitration_call_cost_usd8)
        arb_ans = arb_meta.get("answer") or {}
        arb_slots = arb_ans.get("slots") if isinstance(arb_ans, dict) else None
        if not isinstance(arb_slots, list) or not arb_slots:
            return base
        return reconcile_blind_reading(
            primary_slot, l1_candidates=l1_cands, address=addr, arithmetic_status=arithmetic_status,
            equation_addresses=equation_addresses, arbiter_slot_result=arb_slots[0],
        )

    def _run_grc_agent_batch(
        self, dec: CascadeDecision, adapter: AgentAdapter, route: str, *,
        arithmetic_status: str | None, equation_addresses: tuple[dict[str, Any], ...],
    ) -> tuple[str, int, dict[str, Any] | None, tuple[str, ...], dict[str, Any] | None, dict[str, Any]]:
        assert dec.bundle is not None
        view_bundles = build_grc_bundles(dec.bundle, k=dec.grc_k)
        slot_readings: list[dict[str, Any]] = []
        total_ms = 0
        all_gaps: list[str] = []
        timed_out = False
        last_status = "OK"
        total_paid = 0
        for vb in view_bundles:
            d_status, d_ms, meta, d_gaps = self._dispatch_bundle(vb, route)
            total_ms += d_ms
            meta = meta or {}
            if d_status == "TIMEOUT":
                timed_out = True
                last_status = "TIMEOUT"
                all_gaps.extend(d_gaps)
                continue
            if d_status != "OK":
                last_status = d_status
                all_gaps.extend(d_gaps)
                continue
            actual = meta.get("actual_usd8")
            paid = actual if type(actual) is int and actual >= 0 else self.default_call_cost_usd8
            total_paid += paid
            ans = strip_verbalized_confidence(meta.get("answer") or {})
            slots = ans.get("slots") if isinstance(ans, dict) else None
            if isinstance(slots, list) and slots and isinstance(slots[0], dict):
                slot_readings.append(slots[0])

        reserve_key = f"grc:{dec.target_id}:{dec.bundle.bundle_id}"
        if self.wallet is not None:
            if timed_out:
                self.wallet.freeze(reserve_key, reason="unknown_outcome")
            elif slot_readings:
                self.wallet.settle(reserve_key, total_paid)

        crit = dec.stratum[1] if dec.stratum else "critical_numeric"
        grc = evaluate_grc_readings(slot_readings, criticality=crit)
        if not slot_readings:
            return last_status, total_ms, None, tuple(all_gaps), None, grc.to_dict()
        chosen_slot = next(
            (s for s in slot_readings if str(s.get("raw_lexeme") or s.get("text") or "").strip() == grc.mode_reading),
            slot_readings[0],
        )
        outcome = self._try_arbitrate(dec, chosen_slot, route, arithmetic_status=arithmetic_status, equation_addresses=equation_addresses)
        recon_dict = {
            "action": outcome.action if grc.accepted else "gap",
            "reason": outcome.reason if grc.accepted else "grc_disagreement",
            "state_4": outcome.state_4, "raw_lexeme": outcome.raw_lexeme,
            "value_decimal": str(outcome.value_decimal) if outcome.value_decimal is not None else None,
            "source_arithmetic_mismatch": outcome.source_arithmetic_mismatch,
            "equation_addresses": list(outcome.equation_addresses),
        }
        return "OK", total_ms, {"slots": [chosen_slot]}, tuple(all_gaps), recon_dict, grc.to_dict()

    def execute_gpu_grc(
        self, bundle: Any, *, gpu_engine: Any, k: int = 3, criticality: str = "critical_numeric",
    ) -> GrcResult:
        """Evaluate K geometric crop views on a local GPU VLM, ignoring verbalized confidence."""
        with Image.open(io.BytesIO(bundle.png_bytes)) as im:
            views = build_grc_views(im, k=k)
        readings: list[dict[str, Any]] = []
        for _name, view_img in views:
            req = EngineRequest(
                source_sha=str(bundle.address.get("source_sha", "")),
                page=int(bundle.address.get("page", 1)), crop_box=None,
                dpi=bundle.dpi, matrix=None, image=view_img, address=bundle.address,
            )
            res = gpu_engine.run(req)
            if res.status == "OK" and res.observations:
                readings.append(strip_verbalized_confidence(res.observations[0]))
        return evaluate_grc_readings(readings, criticality=criticality)

    def _resolve_agent_or_facade(
        self,
        dec: CascadeDecision,
        route: str,
        *,
        policy: CascadePolicy,
    ) -> tuple[str, int, dict[str, Any] | None, tuple[str, ...]]:
        """Dispatch a single disputed bundle via unified _dispatch_bundle()."""
        return self._dispatch_bundle(dec.bundle, route, policy=policy)

    def execute_page(
        self, records, *, page_image=None, policy: CascadePolicy,
        registry: EngineRegistry | None = None, document_footnotes: tuple[str, ...] = (),
        table_headers: dict[int, str] | None = None, address_base: dict[str, Any] | None = None,
        critic_scores: dict[int, float] | None = None,
        arithmetic_by_target: dict[str, str] | None = None,
        equation_addresses_by_target: dict[str, tuple[dict[str, Any], ...]] | None = None,
        drift_features_by_cell: dict[int, dict[str, float]] | None = None,
        arithmetic_checks: dict[int, str] | None = None,
    ) -> HybridExecutionReport:
        cascade = self.router.route_page(
            records, page_image=page_image, policy=policy, registry=registry,
            document_footnotes=document_footnotes, table_headers=table_headers,
            address_base=address_base, critic_scores=critic_scores,
            drift_features_by_cell=drift_features_by_cell, arithmetic_checks=arithmetic_checks,
        )
        final_decisions: list[CascadeDecision] = []
        attempts: list[AgentAttemptRecord] = []
        sent = resolved = failed = 0
        for dec in cascade.decisions:
            if dec.action != "escalate_agent":
                final_decisions.append(dec)
                continue
            if self.identity_monitor is not None and self.identity_monitor.quarantined:
                failed += 1
                final_decisions.append(CascadeDecision(dec.target_id, "gap", "route_quarantined", dec.confidence, engine_used=dec.engine_used, bundle=dec.bundle, gaps=dec.gaps + ("route_quarantined",), stratum=dec.stratum, zone=dec.zone, grc_k=dec.grc_k))
                continue
            if sent + dec.grc_k > self.max_agent_calls_per_page:
                failed += 1
                final_decisions.append(CascadeDecision(dec.target_id, "gap", "page_agent_quota_exceeded", dec.confidence, engine_used=dec.engine_used, bundle=dec.bundle, gaps=dec.gaps + ("page_agent_quota_exceeded",), stratum=dec.stratum, zone=dec.zone, grc_k=dec.grc_k))
                continue
            route = dec.engine_used or policy.preferred_agent
            adapter = self.agents.get(route)
            use_facade = adapter is None and self.facade is not None and policy.agent_grant
            if (adapter is None and not use_facade) or dec.bundle is None:
                gap = "agent_adapter_missing" if adapter is None else "missing_evidence_bundle"
                failed += 1
                final_decisions.append(CascadeDecision(dec.target_id, "gap", gap, dec.confidence, engine_used=route, bundle=dec.bundle, gaps=dec.gaps + (gap,), stratum=dec.stratum, zone=dec.zone, grc_k=dec.grc_k))
                continue
            if dec.grc_k > 1 and adapter is not None:
                reserve_key = f"grc:{dec.target_id}:{dec.bundle.bundle_id}"
                if self.wallet is not None and not self.wallet.reserve(reserve_key, dec.grc_k * self.default_call_cost_usd8, pool="primary"):
                    failed += 1
                    final_decisions.append(CascadeDecision(dec.target_id, "gap", "usd8_budget_exceeded", dec.confidence, engine_used=route, bundle=dec.bundle, gaps=dec.gaps + ("usd8_budget_exceeded",), stratum=dec.stratum, zone=dec.zone, grc_k=dec.grc_k))
                    continue
                sent += dec.grc_k
                st_str, ms, ans, g_gaps, recon_dict, grc_dict = self._run_grc_agent_batch(
                    dec, adapter, route, arithmetic_status=(arithmetic_by_target or {}).get(dec.target_id),
                    equation_addresses=(equation_addresses_by_target or {}).get(dec.target_id, ()),
                )
                attempts.append(AgentAttemptRecord(dec.target_id, route, st_str, dec.bundle.bundle_id, ms, ans, g_gaps, recon_dict, grc_dict))
                if st_str == "OK" and recon_dict is not None and recon_dict["action"] != "gap":
                    resolved += 1
                    final_decisions.append(CascadeDecision(dec.target_id, "escalate_agent", recon_dict["reason"], dec.confidence, engine_used=route, bundle=dec.bundle, gaps=dec.gaps, stratum=dec.stratum, zone=dec.zone, grc_k=dec.grc_k))
                else:
                    failed += 1
                    reason = recon_dict["reason"] if (recon_dict is not None and recon_dict["action"] == "gap") else st_str.lower()
                    final_decisions.append(CascadeDecision(dec.target_id, "gap", reason, dec.confidence, engine_used=route, bundle=dec.bundle, gaps=dec.gaps + g_gaps + ((reason,) if reason not in g_gaps else ()), stratum=dec.stratum, zone=dec.zone, grc_k=dec.grc_k))
                continue

            reserve_key = f"pri:{dec.target_id}:{dec.bundle.bundle_id}"
            if self.wallet is not None and not self.wallet.reserve(reserve_key, self.default_call_cost_usd8, pool="primary"):
                failed += 1
                final_decisions.append(CascadeDecision(dec.target_id, "gap", "usd8_budget_exceeded", dec.confidence, engine_used=route, bundle=dec.bundle, gaps=dec.gaps + ("usd8_budget_exceeded",), stratum=dec.stratum, zone=dec.zone, grc_k=1))
                continue
            sent += 1
            r_status, r_ms, meta, r_gaps = self._resolve_agent_or_facade(dec, route, policy=policy)
            meta = meta or {}
            answer = meta.get("answer") if r_status == "OK" else None
            if self.wallet is not None:
                if r_status == "TIMEOUT":
                    self.wallet.freeze(reserve_key, reason="unknown_outcome")
                elif r_status == "OK":
                    actual = meta.get("actual_usd8")
                    paid = actual if type(actual) is int and actual >= 0 else self.default_call_cost_usd8
                    self.wallet.settle(reserve_key, paid)
            recon_dict = None
            if r_status == "OK" and isinstance(answer, dict) and isinstance(answer.get("slots"), list) and answer["slots"]:
                outcome = self._try_arbitrate(dec, answer["slots"][0], route, arithmetic_status=(arithmetic_by_target or {}).get(dec.target_id), equation_addresses=(equation_addresses_by_target or {}).get(dec.target_id, ()))
                recon_dict = {"action": outcome.action, "reason": outcome.reason, "state_4": outcome.state_4, "raw_lexeme": outcome.raw_lexeme, "value_decimal": str(outcome.value_decimal) if outcome.value_decimal is not None else None, "source_arithmetic_mismatch": outcome.source_arithmetic_mismatch, "equation_addresses": list(outcome.equation_addresses)}
            attempts.append(AgentAttemptRecord(dec.target_id, route, r_status, dec.bundle.bundle_id, r_ms, answer, r_gaps, recon_dict))
            if r_status == "OK" and (recon_dict is None or recon_dict["action"] != "gap"):
                resolved += 1
                final_decisions.append(CascadeDecision(dec.target_id, "escalate_agent", recon_dict["reason"] if recon_dict else "agent_resolved", dec.confidence, engine_used=route, bundle=dec.bundle, gaps=dec.gaps, stratum=dec.stratum, zone=dec.zone, grc_k=1))
            else:
                failed += 1
                gap_reason = recon_dict["reason"] if (recon_dict is not None and recon_dict["action"] == "gap") else r_status.lower()
                final_decisions.append(CascadeDecision(dec.target_id, "gap", gap_reason, dec.confidence, engine_used=route, bundle=dec.bundle, gaps=dec.gaps + r_gaps + ((gap_reason,) if gap_reason not in r_gaps else ()), stratum=dec.stratum, zone=dec.zone, grc_k=1))

        return HybridExecutionReport(cascade, tuple(final_decisions), tuple(attempts), sent, resolved, failed, self.wallet.summary() if self.wallet is not None else None)

    def execute_document(self, regions: list[DisputedRegion], *, policy: CascadePolicy, wallet: USD8Wallet | None = None) -> DocumentCascadeReport:
        """Plan global 2-Pass VoI-MCKP (or ADP-HT streaming) routing across a document."""
        return self.router.route_document(regions, policy=policy, wallet=wallet if wallet is not None else self.wallet)

    def execute_math_verification_loop(
        self, graph: MathGraph, *, bundles_by_node: dict[str, Any], policy: CascadePolicy,
        max_probes: int = 8, use_subprocess_worker: bool = False,
    ) -> MathVerificationLoopReport:
        """Iteratively probe top VoI nodes via Blind-First L3 and emit non-mutating overlays."""
        initial = verify_math_graph(graph, use_subprocess_worker=use_subprocess_worker)
        if not policy.agent_grant or initial.overall_status in ("verified_exact", "rounding_policy_gap"):
            return MathVerificationLoopReport(initial, initial, (), 0)
        if self.identity_monitor is not None and self.identity_monitor.quarantined:
            return MathVerificationLoopReport(initial, initial, (), 0)
        route = policy.preferred_agent
        if route not in self.agents and not (self.facade is not None and policy.agent_grant):
            return MathVerificationLoopReport(initial, initial, (), 0)
        nodes_by_id = {n.node_id: n for n in graph.nodes}
        overlays: list[OverlayRecord] = []
        probes_sent = 0
        for probe in initial.l3_probe_queue[:max_probes]:
            bundle, node = bundles_by_node.get(probe.node_id), nodes_by_id.get(probe.node_id)
            if bundle is None or node is None:
                continue
            rkey = f"math:{graph.graph_id}:{probe.node_id}"
            if self.wallet is not None and not self.wallet.reserve(rkey, self.default_call_cost_usd8, pool="primary"):
                break
            probes_sent += 1
            r_status, _r_ms, meta, _r_gaps = self._dispatch_bundle(bundle, route, policy=policy)
            meta = meta or {}
            if self.wallet is not None:
                if r_status == "TIMEOUT":
                    self.wallet.freeze(rkey, reason="unknown_outcome")
                elif r_status == "OK":
                    actual = meta.get("actual_usd8")
                    paid = actual if type(actual) is int and actual >= 0 else self.default_call_cost_usd8
                    self.wallet.settle(rkey, paid)
            ans = meta.get("answer") if r_status == "OK" else None
            slots = ans.get("slots") if isinstance(ans, dict) else None
            if r_status != "OK" or not isinstance(slots, list) or not slots:
                continue
            outcome = self._try_arbitrate(CascadeDecision(probe.node_id, "escalate_agent", "math_voi_probe", 0.0, route, bundle), slots[0], route, arithmetic_status="mismatch", equation_addresses=(node.address,))
            verified_str = str(outcome.value_decimal) if outcome.value_decimal is not None else None
            from adapters.ocr.verifier.rational import parse_exact_fraction
            obs_f, ver_f = parse_exact_fraction(node.observed_value), parse_exact_fraction(verified_str)
            differs_from_l1 = obs_f is not None and ver_f is not None and obs_f != ver_f
            status = "ocr_error_confirmed" if (outcome.action in ("accept_verified", "accept_verbatim") and differs_from_l1) else ("source_arithmetic_defect" if outcome.source_arithmetic_mismatch else "unresolved_conflict")
            overlays.append(build_overlay_record(node_id=probe.node_id, address=node.address, observed_value=node.observed_value, verified_value=verified_str, status=status, layer="lib_ir_overlay", requires_visual_proof=(status == "source_arithmetic_defect")))
            if status in ("ocr_error_confirmed", "source_arithmetic_defect"):
                break
        final = verify_math_graph(graph, use_subprocess_worker=use_subprocess_worker, l3_overlays=overlays)
        return MathVerificationLoopReport(initial, final, tuple(overlays), probes_sent)
