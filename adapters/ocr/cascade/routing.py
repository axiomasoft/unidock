"""Blind-First reconciliation and public facade for VoI-MCKP routing and ADP-HT pacing."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from adapters.ocr.cascade.adp_pacer import AdpHtPacer
from adapters.ocr.cascade.voi_planner import (
    DEFAULT_ACTIONS,
    LOSS_EXACT,
    LOSS_GAP,
    LOSS_MINOR,
    LOSS_OVERRIDE,
    LOSS_SILENT,
    ActionProfile,
    DisputedRegion,
    RoutingPlan,
    _build_blind_bundles,
    _eligible_actions,
    criticality_weight,
    expected_loss,
    plan_voi_mckp,
)
from adapters.providers.protocol import core_parse_decimal, validate_observation_first_slot


@dataclass(frozen=True)
class ReconciliationOutcome:
    action: str  # "accept_verified" | "accept_verbatim" | "accept_state" | "gap"
    reason: str
    state_4: str  # "present" | "zero" | "empty" | "absent" | "gap"
    value_decimal: Decimal | None
    raw_lexeme: str | None
    address: dict[str, Any]
    source_arithmetic_mismatch: bool = False
    needs_arbitration: bool = False
    equation_addresses: tuple[dict[str, Any], ...] = ()
    max_retries: int = 0


def _lexeme_matches_candidates(
    parsed_val: Decimal | None, raw_lexeme: str | None, l1_candidates: Sequence[str]
) -> bool:
    for cand in l1_candidates:
        if raw_lexeme is not None and cand.strip() == raw_lexeme.strip():
            return True
        if parsed_val is not None:
            cand_dec = core_parse_decimal(cand)
            if cand_dec is not None and cand_dec == parsed_val:
                return True
    return False


_NORMALIZED_SLOT_KEYS = frozenset(
    {
        "slot_id",
        "status",
        "state_4",
        "decimal",
        "raw_lexeme",
        "visual_quality",
        "cell_state",
        "uncertainty_reason",
        "gap_reason",
    }
)


def _normalize_slot(slot_result: dict[str, Any]) -> dict[str, Any]:
    if type(slot_result) is dict and set(slot_result.keys()) == _NORMALIZED_SLOT_KEYS:
        return slot_result
    return validate_observation_first_slot(slot_result)


def reconcile_blind_reading(
    slot_result: dict[str, Any],
    *,
    l1_candidates: Sequence[str],
    address: dict[str, Any],
    arithmetic_status: str | None = None,
    equation_addresses: Sequence[dict[str, Any]] = (),
    arbiter_slot_result: dict[str, Any] | None = None,
) -> ReconciliationOutcome:
    """Deterministic core reconciliation of Blind-First Observation-First reading(s)."""
    primary = _normalize_slot(slot_result)
    eq_addrs = tuple(dict(a) for a in equation_addresses)
    if primary["status"] == "gap":
        return ReconciliationOutcome(
            "gap",
            primary["gap_reason"] or "unreadable_gap",
            "gap",
            None,
            primary["raw_lexeme"],
            dict(address),
            equation_addresses=eq_addrs,
        )
    if primary["state_4"] in ("empty", "absent"):
        return ReconciliationOutcome(
            "accept_state",
            f"state_{primary['state_4']}",
            primary["state_4"],
            None,
            primary["raw_lexeme"],
            dict(address),
            equation_addresses=eq_addrs,
        )

    p_dec: Decimal | None = primary["decimal"]
    p_raw: str | None = primary["raw_lexeme"]
    p_sharp = primary["visual_quality"] == "sharp"
    agrees_l1 = _lexeme_matches_candidates(p_dec, p_raw, l1_candidates)

    arb: dict[str, Any] | None = None
    if arbiter_slot_result is not None:
        arb = _normalize_slot(arbiter_slot_result)
        if arb["status"] == "gap":
            return ReconciliationOutcome(
                "gap",
                arb["gap_reason"] or "cross_family_conflict",
                "gap",
                None,
                p_raw,
                dict(address),
                equation_addresses=eq_addrs,
            )

    if arithmetic_status == "mismatch":
        if arb is not None:
            arb_agrees = arb["state_4"] == primary["state_4"] and arb["decimal"] == p_dec
            if p_sharp and arb["visual_quality"] == "sharp" and arb_agrees:
                return ReconciliationOutcome(
                    "accept_verbatim",
                    "source_arithmetic_mismatch",
                    primary["state_4"],
                    p_dec,
                    p_raw,
                    dict(address),
                    source_arithmetic_mismatch=True,
                    equation_addresses=eq_addrs,
                )
            return ReconciliationOutcome(
                "gap",
                "cross_family_conflict",
                "gap",
                None,
                p_raw,
                dict(address),
                equation_addresses=eq_addrs,
            )
        if p_sharp and agrees_l1:
            return ReconciliationOutcome(
                "accept_verbatim",
                "source_arithmetic_mismatch",
                primary["state_4"],
                p_dec,
                p_raw,
                dict(address),
                source_arithmetic_mismatch=True,
                equation_addresses=eq_addrs,
            )
        return ReconciliationOutcome(
            "gap",
            "unresolved_disagreement",
            "gap",
            None,
            p_raw,
            dict(address),
            needs_arbitration=True,
            equation_addresses=eq_addrs,
        )

    if agrees_l1:
        return ReconciliationOutcome(
            "accept_verified",
            "blind_agrees_l1",
            primary["state_4"],
            p_dec,
            p_raw,
            dict(address),
            equation_addresses=eq_addrs,
        )
    if arb is None:
        return ReconciliationOutcome(
            "gap",
            "unresolved_disagreement",
            "gap",
            None,
            p_raw,
            dict(address),
            needs_arbitration=True,
            equation_addresses=eq_addrs,
        )
    a_dec: Decimal | None = arb["decimal"]
    a_raw: str | None = arb["raw_lexeme"]
    a_sharp = arb["visual_quality"] == "sharp"
    if p_sharp and a_sharp and arb["state_4"] == primary["state_4"] and a_dec == p_dec:
        return ReconciliationOutcome(
            "accept_verified",
            "cross_family_agreement",
            primary["state_4"],
            p_dec,
            p_raw,
            dict(address),
            equation_addresses=eq_addrs,
        )
    if a_sharp and _lexeme_matches_candidates(a_dec, a_raw, l1_candidates):
        return ReconciliationOutcome(
            "accept_verified",
            "arbiter_agrees_l1",
            arb["state_4"],
            a_dec,
            a_raw,
            dict(address),
            equation_addresses=eq_addrs,
        )
    return ReconciliationOutcome(
        "gap",
        "cross_family_conflict",
        "gap",
        None,
        p_raw,
        dict(address),
        equation_addresses=eq_addrs,
    )


__all__ = [
    "DEFAULT_ACTIONS",
    "LOSS_EXACT",
    "LOSS_GAP",
    "LOSS_MINOR",
    "LOSS_OVERRIDE",
    "LOSS_SILENT",
    "ActionProfile",
    "AdpHtPacer",
    "DisputedRegion",
    "ReconciliationOutcome",
    "RoutingPlan",
    "_build_blind_bundles",
    "_eligible_actions",
    "criticality_weight",
    "expected_loss",
    "plan_voi_mckp",
    "reconcile_blind_reading",
]
