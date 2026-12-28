"""Bundle dispatch (AgentFacade + AgentAdapter), GRC batch execution, and wallet settlement."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from adapters.ocr.cascade.cascade import CascadeDecision, CascadePolicy
from adapters.ocr.cascade.grc import (
    build_grc_bundles,
    evaluate_grc_readings,
    strip_verbalized_confidence,
)
from adapters.ocr.cascade.routing import ReconciliationOutcome, reconcile_blind_reading
from adapters.ocr.engines.registry import AgentAdapter, EngineResult
from adapters.providers.billing import USD8Wallet
from adapters.providers.identity_monitor import RouteIdentityMonitor


def invoke_bundle(adapter: AgentAdapter, bundle: Any) -> EngineResult:
    """Invoke a legacy/test AgentAdapter in observation_first mode with backwards-compatible fallback."""
    slot_map = getattr(bundle, "slot_map", None) or {}
    targets = tuple(slot_map.keys()) if slot_map else ("AA",)
    try:
        return adapter.run_bundle(bundle, targets=targets, response_mode="observation_first")
    except TypeError:
        return adapter.run_bundle(bundle)


def reconcile_wallet_outcome(
    wallet: USD8Wallet | None,
    reserve_key: str,
    status: str,
    *,
    paid_usd8: int,
    reason_prefix: str,
) -> None:
    """Finalize a wallet reservation without ever leaking `held` funds on error."""
    if wallet is None:
        return
    if status == "TIMEOUT":
        wallet.freeze(reserve_key, reason="unknown_outcome")
    elif status == "OK":
        wallet.settle(reserve_key, paid_usd8)
    else:
        wallet.release(reserve_key, reason=f"{reason_prefix}:{status.lower()}")


def resolve_paid_usd8(meta: dict[str, Any], default_cost: int) -> int:
    actual = meta.get("actual_usd8")
    return actual if type(actual) is int and actual >= 0 else default_cost


def dispatch_bundle(
    bundle: Any,
    route: str,
    *,
    agents: dict[str, AgentAdapter],
    arbitration_agents: dict[str, AgentAdapter],
    facade: Any,
    identity_monitor: RouteIdentityMonitor | None,
    wallet: USD8Wallet | None,
    default_call_cost_usd8: int,
    arbitration_call_cost_usd8: int,
    policy: CascadePolicy | None = None,
    is_arbitration: bool = False,
) -> tuple[str, int, dict[str, Any] | None, tuple[str, ...]]:
    """Unified dispatcher preferring AgentFacade (`observation_first`); falls back to injected adapters."""
    agent_map = arbitration_agents if is_arbitration else agents
    allow_facade = (facade is not None) and (policy is None or policy.agent_grant)
    if allow_facade and route not in agent_map and bundle is not None:
        from adapters.providers import SelectionPolicy

        art = bundle.to_artifact() if hasattr(bundle, "to_artifact") else bundle
        slot_map = getattr(bundle, "slot_map", None) or {}
        targets = tuple(slot_map.keys()) if slot_map else ("AA",)
        exec_kwargs: dict[str, Any] = {
            "targets": targets,
            "constraints": SelectionPolicy(preferred_profile=route),
        }
        if wallet is not None and getattr(facade, "wallet", None) is wallet:
            exec_kwargs["reserve_usd8"] = 0
        f_resp = facade.execute("observation_first", art, **exec_kwargs)
        prov = f_resp.provenance
        fallback_cost = arbitration_call_cost_usd8 if is_arbitration else default_call_cost_usd8
        reported_cost = getattr(prov, "cost_usd8", None) if prov is not None else None
        actual_cost = reported_cost if (type(reported_cost) is int and reported_cost >= 0) else fallback_cost
        meta = {
            "reported_model": prov.reported_model if prov is not None else None,
            "answer": f_resp.data if f_resp.ok else None,
            "actual_usd8": actual_cost if f_resp.ok else 0,
        }
        if identity_monitor is not None and f_resp.ok and prov is not None:
            identity_monitor.observe_reported_model(prov.reported_model)
        status = "OK" if f_resp.ok else str(f_resp.status or "PROVIDER_ERROR").upper()
        return status, (int(prov.latency_ms) if prov is not None else 0), meta, tuple(f_resp.gaps)

    adapter = agent_map.get(route)
    if adapter is not None and bundle is not None:
        res: EngineResult = invoke_bundle(adapter, bundle)
        meta = res.observations[0] if res.observations else {}
        if identity_monitor is not None and res.status in ("OK", "MODEL_MISMATCH", "MODEL_UNVERIFIED"):
            reported = meta.get("reported_model")
            identity_monitor.observe_reported_model(str(reported) if isinstance(reported, str) else None)
        return res.status, res.elapsed_ms, meta, res.gaps

    gap = "agent_adapter_missing" if adapter is None else "missing_evidence_bundle"
    return gap.upper(), 0, None, (gap,)


def try_arbitrate(
    dec: CascadeDecision,
    primary_slot: dict[str, Any],
    primary_route: str,
    *,
    arbitration_agents: dict[str, AgentAdapter],
    wallet: USD8Wallet | None,
    arbitration_call_cost_usd8: int,
    dispatch_fn: Callable[..., tuple[str, int, dict[str, Any] | None, tuple[str, ...]]],
    arithmetic_status: str | None,
    equation_addresses: tuple[dict[str, Any], ...],
    policy: CascadePolicy | None = None,
) -> ReconciliationOutcome:
    """Reconcile a blind reading and dispatch a cross-family arbiter when required."""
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
    arb_route = next((r for r in arbitration_agents if r != primary_route), None)
    if arb_route is None or dec.bundle is None:
        return base
    arb_key = f"arb:{dec.target_id}:{arb_route}"
    if wallet is not None and not wallet.reserve(arb_key, arbitration_call_cost_usd8, pool="arbitration"):
        return base
    arb_status, _arb_ms, arb_meta, _arb_gaps = dispatch_fn(dec.bundle, arb_route, policy=policy, is_arbitration=True)
    arb_meta = arb_meta or {}
    reconcile_wallet_outcome(
        wallet,
        arb_key,
        arb_status,
        paid_usd8=resolve_paid_usd8(arb_meta, arbitration_call_cost_usd8),
        reason_prefix="arb_failed",
    )
    if arb_status != "OK" or not arb_meta:
        return base
    arb_ans = arb_meta.get("answer") or {}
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


def run_grc_agent_batch(
    dec: CascadeDecision,
    route: str,
    *,
    wallet: USD8Wallet | None,
    default_call_cost_usd8: int,
    dispatch_fn: Callable[..., tuple[str, int, dict[str, Any] | None, tuple[str, ...]]],
    arbitrate_fn: Callable[..., ReconciliationOutcome],
    arithmetic_status: str | None,
    equation_addresses: tuple[dict[str, Any], ...],
    policy: CascadePolicy | None = None,
) -> tuple[str, int, dict[str, Any] | None, tuple[str, ...], dict[str, Any] | None, dict[str, Any]]:
    """Run K geometric consistency views through either AgentFacade or injected AgentAdapter."""
    if dec.bundle is None:
        raise ValueError("grc_decision_missing_bundle")
    view_bundles = build_grc_bundles(dec.bundle, k=dec.grc_k)
    slot_readings: list[dict[str, Any]] = []
    total_ms = total_paid = 0
    all_gaps: list[str] = []
    timed_out = False
    last_status = "OK"

    for vb in view_bundles:
        d_status, d_ms, meta, d_gaps = dispatch_fn(vb, route, policy=policy)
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
        total_paid += resolve_paid_usd8(meta, default_call_cost_usd8)
        ans = strip_verbalized_confidence(meta.get("answer") or {})
        slots = ans.get("slots") if isinstance(ans, dict) else None
        if isinstance(slots, list) and slots and isinstance(slots[0], dict):
            slot_readings.append(slots[0])

    reserve_key = f"grc:{dec.target_id}:{dec.bundle.bundle_id}"
    if wallet is not None:
        if timed_out:
            wallet.freeze(reserve_key, reason="unknown_outcome")
        elif slot_readings:
            wallet.settle(reserve_key, total_paid)
        else:
            wallet.release(reserve_key, reason=f"grc_failed:{last_status.lower()}")

    crit = dec.stratum[1] if dec.stratum else "critical_numeric"
    grc = evaluate_grc_readings(slot_readings, criticality=crit)
    if not slot_readings:
        return last_status, total_ms, None, tuple(all_gaps), None, grc.to_dict()
    chosen_slot = next(
        (s for s in slot_readings if str(s.get("raw_lexeme") or s.get("text") or "").strip() == grc.mode_reading),
        slot_readings[0],
    )
    outcome = arbitrate_fn(
        dec,
        chosen_slot,
        route,
        arithmetic_status=arithmetic_status,
        equation_addresses=equation_addresses,
        policy=policy,
    )
    recon_dict = {
        "action": outcome.action if grc.accepted else "gap",
        "reason": outcome.reason if grc.accepted else "grc_disagreement",
        "state_4": outcome.state_4,
        "raw_lexeme": outcome.raw_lexeme,
        "value_decimal": str(outcome.value_decimal) if outcome.value_decimal is not None else None,
        "source_arithmetic_mismatch": outcome.source_arithmetic_mismatch,
        "equation_addresses": list(outcome.equation_addresses),
    }
    return "OK", total_ms, {"slots": [chosen_slot]}, tuple(all_gaps), recon_dict, grc.to_dict()


__all__ = [
    "dispatch_bundle",
    "invoke_bundle",
    "reconcile_wallet_outcome",
    "resolve_paid_usd8",
    "run_grc_agent_batch",
    "try_arbitrate",
]
