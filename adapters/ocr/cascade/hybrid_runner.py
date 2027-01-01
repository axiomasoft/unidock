"""Hybrid cascade executor dispatching only disputed tails to Blind-First VLM/CLI adapters."""

from __future__ import annotations

import io
from dataclasses import dataclass, field
from typing import Any

from PIL import Image

from adapters.ocr.cascade.batch_dispatcher import (
    dispatch_bundle,
    reconcile_wallet_outcome,
    resolve_paid_usd8,
    run_grc_agent_batch,
    try_arbitrate,
)
from adapters.ocr.cascade.batch_dispatcher import (
    invoke_bundle as _invoke_bundle,
)
from adapters.ocr.cascade.cascade import (
    CascadeDecision,
    CascadePolicy,
    CascadeReport,
    CascadeRouter,
    DocumentCascadeReport,
)
from adapters.ocr.cascade.grc import (
    GrcResult,
    build_grc_views,
    evaluate_grc_readings,
    strip_verbalized_confidence,
)
from adapters.ocr.cascade.math_loop import MathVerificationLoopReport, run_math_verification_loop
from adapters.ocr.cascade.routing import DisputedRegion, ReconciliationOutcome
from adapters.ocr.engines.registry import AgentAdapter, EngineRegistry, EngineRequest
from adapters.ocr.verifier import MathGraph
from adapters.providers.billing import USD8Wallet
from adapters.providers.identity_monitor import RouteIdentityMonitor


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
            "target_id": self.target_id,
            "route": self.route,
            "status": self.status,
            "bundle_id": self.bundle_id,
            "latency_ms": self.latency_ms,
            "answer": self.answer,
            "gaps": list(self.gaps),
            "reconciliation": self.reconciliation,
            "grc": self.grc,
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


def _gap_decision(
    dec: CascadeDecision,
    reason: str,
    *,
    route: str | None = None,
    extra_gaps: tuple[str, ...] = (),
    grc_k: int | None = None,
) -> CascadeDecision:
    tail = extra_gaps + ((reason,) if reason not in extra_gaps else ())
    return CascadeDecision(
        dec.target_id,
        "gap",
        reason,
        dec.confidence,
        engine_used=route if route is not None else dec.engine_used,
        bundle=dec.bundle,
        gaps=dec.gaps + tail,
        stratum=dec.stratum,
        zone=dec.zone,
        grc_k=dec.grc_k if grc_k is None else grc_k,
    )


def _outcome_to_dict(outcome: ReconciliationOutcome) -> dict[str, Any]:
    return {
        "action": outcome.action,
        "reason": outcome.reason,
        "state_4": outcome.state_4,
        "raw_lexeme": outcome.raw_lexeme,
        "value_decimal": str(outcome.value_decimal) if outcome.value_decimal is not None else None,
        "source_arithmetic_mismatch": outcome.source_arithmetic_mismatch,
        "equation_addresses": list(outcome.equation_addresses),
    }


class HybridCascadeExecutor:
    """Runs CascadeRouter with max_retries=0, USD8Wallet reservation, GRC batches, and quarantine."""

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
        model_bundle: Any = None,
        registry_root: Any = None,
        model_load_policy: Any = None,
        catalog_keys: Any = None,
    ) -> tuple[HybridCascadeExecutor, EngineRegistry, CascadePolicy]:
        """Build executor, registry, and policy from ToolsConfig via AgentFacade (zero cli_live)."""
        eff_bundle = model_bundle
        if eff_bundle is None and registry_root is not None:
            from adapters.ocr.engines.model_loader import ModelBundleLoader, ModelLoadError

            eff_bundle = ModelBundleLoader(registry_root, policy=model_load_policy).load_bundle(
                catalog_keys=catalog_keys
            )
            if not eff_bundle.loaded_versions:
                raise ModelLoadError("empty_registry_catalog")
        registry = config.build_registry(
            gpu_available=gpu_available,
            gpu_runner=gpu_runner,
            critic_scorer=critic_scorer,
            critic_model=critic_model,
            paddle_runner=paddle_runner,
            model_bundle=eff_bundle,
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
        return dispatch_bundle(
            bundle,
            route,
            agents=self.agents,
            arbitration_agents=self.arbitration_agents,
            facade=self.facade,
            identity_monitor=self.identity_monitor,
            wallet=self.wallet,
            default_call_cost_usd8=self.default_call_cost_usd8,
            arbitration_call_cost_usd8=self.arbitration_call_cost_usd8,
            policy=policy,
            is_arbitration=is_arbitration,
        )

    def _try_arbitrate(
        self,
        dec: CascadeDecision,
        primary_slot: dict[str, Any],
        primary_route: str,
        *,
        arithmetic_status: str | None,
        equation_addresses: tuple[dict[str, Any], ...],
        policy: CascadePolicy | None = None,
    ) -> ReconciliationOutcome:
        return try_arbitrate(
            dec,
            primary_slot,
            primary_route,
            arbitration_agents=self.arbitration_agents,
            wallet=self.wallet,
            arbitration_call_cost_usd8=self.arbitration_call_cost_usd8,
            dispatch_fn=self._dispatch_bundle,
            arithmetic_status=arithmetic_status,
            equation_addresses=equation_addresses,
            policy=policy,
        )

    def execute_gpu_grc(
        self,
        bundle: Any,
        *,
        gpu_engine: Any,
        k: int = 3,
        criticality: str = "critical_numeric",
    ) -> GrcResult:
        """Evaluate K geometric crop views on a local GPU VLM, ignoring verbalized confidence."""
        with Image.open(io.BytesIO(bundle.png_bytes)) as im:
            views = build_grc_views(im, k=k)
        readings: list[dict[str, Any]] = []
        for _name, view_img in views:
            req = EngineRequest(
                source_sha=str(bundle.address.get("source_sha", "")),
                page=int(bundle.address.get("page", 1)),
                crop_box=None,
                dpi=bundle.dpi,
                matrix=None,
                image=view_img,
                address=bundle.address,
            )
            res = gpu_engine.run(req)
            if res.status == "OK" and res.observations:
                readings.append(strip_verbalized_confidence(res.observations[0]))
        return evaluate_grc_readings(readings, criticality=criticality)

    def _execute_grc_decision(
        self,
        dec: CascadeDecision,
        route: str,
        *,
        policy: CascadePolicy,
        arithmetic_status: str | None,
        equation_addresses: tuple[dict[str, Any], ...],
    ) -> tuple[CascadeDecision, AgentAttemptRecord | None, int, bool]:
        if dec.bundle is None:
            raise ValueError("grc_decision_missing_bundle")
        reserve_key = f"grc:{dec.target_id}:{dec.bundle.bundle_id}"
        if self.wallet is not None and not self.wallet.reserve(
            reserve_key, dec.grc_k * self.default_call_cost_usd8, pool="primary"
        ):
            return _gap_decision(dec, "usd8_budget_exceeded", route=route), None, 0, False
        st_str, ms, ans, g_gaps, recon_dict, grc_dict = run_grc_agent_batch(
            dec,
            route,
            wallet=self.wallet,
            default_call_cost_usd8=self.default_call_cost_usd8,
            dispatch_fn=self._dispatch_bundle,
            arbitrate_fn=self._try_arbitrate,
            arithmetic_status=arithmetic_status,
            equation_addresses=equation_addresses,
            policy=policy,
        )
        attempt = AgentAttemptRecord(
            dec.target_id, route, st_str, dec.bundle.bundle_id, ms, ans, g_gaps, recon_dict, grc_dict
        )
        if st_str == "OK" and recon_dict is not None and recon_dict["action"] != "gap":
            resolved_dec = CascadeDecision(
                dec.target_id,
                "escalate_agent",
                recon_dict["reason"],
                dec.confidence,
                engine_used=route,
                bundle=dec.bundle,
                gaps=dec.gaps,
                stratum=dec.stratum,
                zone=dec.zone,
                grc_k=dec.grc_k,
            )
            return resolved_dec, attempt, dec.grc_k, True
        reason = (
            recon_dict["reason"]
            if (recon_dict is not None and recon_dict["action"] == "gap")
            else ("missing_observation_slots" if st_str == "OK" else st_str.lower())
        )
        return _gap_decision(dec, reason, route=route, extra_gaps=g_gaps), attempt, dec.grc_k, False

    def _execute_single_decision(
        self,
        dec: CascadeDecision,
        route: str,
        *,
        policy: CascadePolicy,
        arithmetic_status: str | None,
        equation_addresses: tuple[dict[str, Any], ...],
    ) -> tuple[CascadeDecision, AgentAttemptRecord | None, int, bool]:
        if dec.bundle is None:
            raise ValueError("single_decision_missing_bundle")
        reserve_key = f"pri:{dec.target_id}:{dec.bundle.bundle_id}"
        if self.wallet is not None and not self.wallet.reserve(
            reserve_key, self.default_call_cost_usd8, pool="primary"
        ):
            return _gap_decision(dec, "usd8_budget_exceeded", route=route, grc_k=1), None, 0, False
        r_status, r_ms, meta, r_gaps = self._dispatch_bundle(dec.bundle, route, policy=policy)
        meta = meta or {}
        answer = meta.get("answer") if r_status == "OK" else None
        reconcile_wallet_outcome(
            self.wallet,
            reserve_key,
            r_status,
            paid_usd8=resolve_paid_usd8(meta, self.default_call_cost_usd8),
            reason_prefix="dispatch_failed",
        )
        recon_dict = None
        if r_status == "OK" and isinstance(answer, dict) and isinstance(answer.get("slots"), list) and answer["slots"]:
            outcome = self._try_arbitrate(
                dec,
                answer["slots"][0],
                route,
                arithmetic_status=arithmetic_status,
                equation_addresses=equation_addresses,
                policy=policy,
            )
            recon_dict = _outcome_to_dict(outcome)
        attempt = AgentAttemptRecord(
            dec.target_id, route, r_status, dec.bundle.bundle_id, r_ms, answer, r_gaps, recon_dict
        )
        # Fail closed when structured observation_first slots are missing (never bypass arbitration).
        if r_status == "OK" and recon_dict is not None and recon_dict["action"] != "gap":
            resolved_dec = CascadeDecision(
                dec.target_id,
                "escalate_agent",
                recon_dict["reason"],
                dec.confidence,
                engine_used=route,
                bundle=dec.bundle,
                gaps=dec.gaps,
                stratum=dec.stratum,
                zone=dec.zone,
                grc_k=1,
            )
            return resolved_dec, attempt, 1, True
        gap_reason = (
            recon_dict["reason"]
            if (recon_dict is not None and recon_dict["action"] == "gap")
            else ("missing_observation_slots" if r_status == "OK" else r_status.lower())
        )
        return _gap_decision(dec, gap_reason, route=route, extra_gaps=r_gaps, grc_k=1), attempt, 1, False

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
        drift_features_by_cell: dict[int, dict[str, float]] | None = None,
        arithmetic_checks: dict[int, str] | None = None,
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
            drift_features_by_cell=drift_features_by_cell,
            arithmetic_checks=arithmetic_checks,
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
                final_decisions.append(_gap_decision(dec, "route_quarantined"))
                continue
            if sent + dec.grc_k > self.max_agent_calls_per_page:
                failed += 1
                final_decisions.append(_gap_decision(dec, "page_agent_quota_exceeded"))
                continue
            route = dec.engine_used or policy.preferred_agent
            adapter = self.agents.get(route)
            use_facade = adapter is None and self.facade is not None and policy.agent_grant
            if (adapter is None and not use_facade) or dec.bundle is None:
                gap = "agent_adapter_missing" if (adapter is None and not use_facade) else "missing_evidence_bundle"
                failed += 1
                final_decisions.append(_gap_decision(dec, gap, route=route))
                continue
            runner = self._execute_grc_decision if dec.grc_k > 1 else self._execute_single_decision
            out_dec, attempt, calls_used, ok = runner(
                dec,
                route,
                policy=policy,
                arithmetic_status=(arithmetic_by_target or {}).get(dec.target_id),
                equation_addresses=(equation_addresses_by_target or {}).get(dec.target_id, ()),
            )
            sent += calls_used
            if attempt is not None:
                attempts.append(attempt)
            resolved += int(ok)
            failed += int(not ok)
            final_decisions.append(out_dec)

        return HybridExecutionReport(
            cascade,
            tuple(final_decisions),
            tuple(attempts),
            sent,
            resolved,
            failed,
            self.wallet.summary() if self.wallet is not None else None,
        )

    def execute_document(
        self,
        regions: list[DisputedRegion],
        *,
        policy: CascadePolicy,
        wallet: USD8Wallet | None = None,
    ) -> DocumentCascadeReport:
        """Plan global 2-Pass VoI-MCKP (or ADP-HT streaming) routing across a document."""
        return self.router.route_document(regions, policy=policy, wallet=wallet if wallet is not None else self.wallet)

    def execute_math_verification_loop(
        self,
        graph: MathGraph,
        *,
        bundles_by_node: dict[str, Any],
        policy: CascadePolicy,
        max_probes: int = 8,
        use_subprocess_worker: bool = False,
    ) -> MathVerificationLoopReport:
        return run_math_verification_loop(
            self,
            graph,
            bundles_by_node=bundles_by_node,
            policy=policy,
            max_probes=max_probes,
            use_subprocess_worker=use_subprocess_worker,
        )


__all__ = [
    "AgentAttemptRecord",
    "HybridCascadeExecutor",
    "HybridExecutionReport",
    "MathVerificationLoopReport",
    "_invoke_bundle",
]
