"""2-Pass VoI-MCKP router, streaming ADP-HT pacer, and Blind-First reconciliation."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
import math
from typing import Any

from adapters.ocr.cascade.evidence import assert_no_forbidden_keys, som_tag
from adapters.ocr.cascade.packing import CONTACT_SHEET_MAX_CROP_WIDTH, CONTACT_SHEET_MAX_SLOTS
from adapters.providers.billing import USD8Wallet
from adapters.providers.protocol import core_parse_decimal, validate_observation_first_slot

LOSS_EXACT = Decimal("0")
LOSS_GAP = Decimal("1")
LOSS_MINOR = Decimal("10")
LOSS_SILENT = Decimal("100")
LOSS_OVERRIDE = Decimal("150")


@dataclass(frozen=True)
class DisputedRegion:
    """Internal core routing item; `ocr_candidates` must never be serialized to L3 wire."""

    target_id: str
    address: dict[str, Any]
    page: int
    p_local_err: Decimal
    eq_centrality: Decimal = Decimal("0")
    magnitude_score: Decimal = Decimal("0")
    layout_ambiguous: bool = False
    border_ink_contact: bool = False
    crop_w_px: int = 224
    crop_h_px: int = 112
    pi_ext: Decimal = Decimal("1")  # narrowing_only multiplier (>= 1)
    ocr_candidates: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not (Decimal("0") <= self.p_local_err <= Decimal("1")):
            raise ValueError("invalid_p_local_err")
        if not (Decimal("0") <= self.eq_centrality <= Decimal("1")):
            raise ValueError("invalid_eq_centrality")
        if not (Decimal("0") <= self.magnitude_score <= Decimal("1")):
            raise ValueError("invalid_magnitude_score")
        if self.pi_ext < Decimal("1"):
            raise ValueError("pi_ext_must_be_narrowing_only")


def criticality_weight(region: DisputedRegion) -> Decimal:
    """Domain-neutral weight: (1 + 9*Centrality_eq + 2*Scale_digits) * pi_ext."""
    return (
        Decimal("1")
        + Decimal("9") * region.eq_centrality
        + Decimal("2") * region.magnitude_score
    ) * region.pi_ext


@dataclass(frozen=True)
class ActionProfile:
    name: str
    cost_usd8: int
    p_resolve: Decimal
    p_silent: Decimal
    p_resolve_ambiguous: Decimal | None = None
    p_silent_ambiguous: Decimal | None = None

    def probs_for(self, region: DisputedRegion) -> tuple[Decimal, Decimal]:
        if region.layout_ambiguous and self.p_resolve_ambiguous is not None and self.p_silent_ambiguous is not None:
            return self.p_resolve_ambiguous, self.p_silent_ambiguous
        return self.p_resolve, self.p_silent


DEFAULT_ACTIONS: dict[str, ActionProfile] = {
    "accept_local": ActionProfile("accept_local", 0, Decimal("0"), Decimal("0")),
    "gap_human": ActionProfile("gap_human", 0, Decimal("0"), Decimal("0")),
    "gpu_vlm": ActionProfile(
        "gpu_vlm",
        0,
        Decimal("0.85"),
        Decimal("0.003"),
        p_resolve_ambiguous=Decimal("0.70"),
        p_silent_ambiguous=Decimal("0.006"),
    ),
    "contact_sheet_cheap": ActionProfile(
        "contact_sheet_cheap",
        13_000,
        Decimal("0.80"),
        Decimal("0.004"),
        p_resolve_ambiguous=Decimal("0.55"),
        p_silent_ambiguous=Decimal("0.009"),
    ),
    "two_scale_strong": ActionProfile(
        "two_scale_strong",
        178_000,
        Decimal("0.94"),
        Decimal("0.0015"),
    ),
}


def expected_loss(
    region: DisputedRegion,
    action: str,
    *,
    action_profiles: Mapping[str, ActionProfile] | None = None,
    l_silent: Decimal = LOSS_SILENT,
    l_gap: Decimal = LOSS_GAP,
) -> Decimal:
    """Compute exact Decimal asymmetric expected loss for `(region, action)`."""
    w = criticality_weight(region)
    if action == "accept_local":
        return l_silent * region.p_local_err * w
    if action == "gap_human":
        return l_gap * w
    profiles = action_profiles or DEFAULT_ACTIONS
    prof = profiles[action]
    p_res, p_sil = prof.probs_for(region)
    p_gap = max(Decimal("0"), Decimal("1") - p_res - p_sil)
    return w * (l_gap * p_gap + l_silent * p_sil)


def _eligible_actions(region: DisputedRegion, allowed: Sequence[str]) -> list[str]:
    out: list[str] = []
    for name in allowed:
        if name in ("accept_local", "gap_human"):
            continue
        if name == "contact_sheet_cheap" and (
            region.border_ink_contact or region.crop_w_px > CONTACT_SHEET_MAX_CROP_WIDTH
        ):
            continue
        out.append(name)
    return out


def _build_blind_bundles(
    regions: Sequence[DisputedRegion],
    chosen: Sequence[str],
    *,
    max_per_sheet: int = CONTACT_SHEET_MAX_SLOTS,
) -> list[dict[str, Any]]:
    bundles: list[dict[str, Any]] = []
    cs_queue = [r for r, a in zip(regions, chosen) if a == "contact_sheet_cheap"]
    for b_idx in range(0, len(cs_queue), max_per_sheet):
        chunk = cs_queue[b_idx : b_idx + max_per_sheet]
        slots = [
            {
                "som_id": som_tag(s_idx),
                "address": dict(r.address),
                "crop_px": [max(r.crop_w_px, 224), max(r.crop_h_px, 112)],
            }
            for s_idx, r in enumerate(chunk)
        ]
        bundle = {
            "bundle_id": f"cs-{b_idx // max_per_sheet:03d}",
            "mode": "contact_sheet_3x3_som",
            "blind_pixels_only": True,
            "max_retries": 0,
            "slots": slots,
        }
        assert_no_forbidden_keys(bundle)
        bundles.append(bundle)

    for r, a in zip(regions, chosen):
        if a in ("two_scale_strong", "gpu_vlm"):
            bundle = {
                "bundle_id": f"ts-{r.target_id}",
                "mode": "two_scale_same_turn_cpi",
                "action": a,
                "blind_pixels_only": True,
                "mask_totals_in_context": True,
                "max_retries": 0,
                "address": dict(r.address),
                "detail_crop_px": [max(r.crop_w_px, 224), max(r.crop_h_px, 200)],
            }
            assert_no_forbidden_keys(bundle)
            bundles.append(bundle)
    return bundles


@dataclass(frozen=True)
class RoutingPlan:
    decisions: dict[str, str]
    bundles: tuple[dict[str, Any], ...]
    reserved_primary_usd8: int
    total_expected_loss: Decimal
    algorithm: str = "voi_mckp_2pass"
    wallet_summary: dict[str, Any] = field(default_factory=dict)


def plan_voi_mckp(
    regions: Sequence[DisputedRegion],
    wallet: USD8Wallet,
    *,
    allowed_actions: Sequence[str] = ("contact_sheet_cheap", "two_scale_strong"),
    action_profiles: Mapping[str, ActionProfile] | None = None,
    max_per_sheet: int = CONTACT_SHEET_MAX_SLOTS,
    l_silent: Decimal = LOSS_SILENT,
    l_gap: Decimal = LOSS_GAP,
) -> RoutingPlan:
    """Global 2-Pass VoI-MCKP planner reserving strictly within wallet's primary (80%) pool."""
    profiles = action_profiles or DEFAULT_ACTIONS
    chosen: list[str] = []
    for r in regions:
        acc_loss = expected_loss(r, "accept_local", action_profiles=profiles, l_silent=l_silent, l_gap=l_gap)
        gap_loss = expected_loss(r, "gap_human", action_profiles=profiles, l_silent=l_silent, l_gap=l_gap)
        chosen.append("accept_local" if acc_loss <= gap_loss else "gap_human")

    # Build upper convex hull of (cost_usd8, delta_VoI) per region.
    upgrades: list[tuple[Decimal, int, int, str, int, str, str]] = []
    free_upgrades: list[tuple[Decimal, int, str]] = []
    for idx, r in enumerate(regions):
        base_loss = expected_loss(r, chosen[idx], action_profiles=profiles, l_silent=l_silent, l_gap=l_gap)
        pts: list[tuple[int, Decimal, str]] = [(0, Decimal("0"), chosen[idx])]
        for act in _eligible_actions(r, allowed_actions):
            prof = profiles[act]
            gain = base_loss - expected_loss(r, act, action_profiles=profiles, l_silent=l_silent, l_gap=l_gap)
            if gain <= 0:
                continue
            if prof.cost_usd8 == 0:
                free_upgrades.append((gain, idx, act))
            else:
                pts.append((prof.cost_usd8, gain, act))
        pts.sort(key=lambda t: (t[0], -t[1]))
        hull = [pts[0]]
        for p in pts[1:]:
            if p[1] <= hull[-1][1]:
                continue
            while len(hull) >= 2:
                c1, g1, _ = hull[-2]
                c2, g2, _ = hull[-1]
                c3, g3, _ = p
                if (g2 - g1) * Decimal(c3 - c2) <= (g3 - g2) * Decimal(c2 - c1):
                    hull.pop()
                else:
                    break
            hull.append(p)
        for j in range(1, len(hull)):
            dc = hull[j][0] - hull[j - 1][0]
            dg = hull[j][1] - hull[j - 1][1]
            if dc > 0 and dg > 0:
                upgrades.append((dg / Decimal(dc), -r.page, idx, r.target_id, dc, hull[j - 1][2], hull[j][2]))

    # Apply best zero-cost upgrades (e.g., local gpu_vlm) first if allowed.
    free_upgrades.sort(key=lambda t: (t[0], -t[1]), reverse=True)
    for _, idx, act in free_upgrades:
        if chosen[idx] in ("accept_local", "gap_human"):
            chosen[idx] = act

    # Greedy incremental LP-MCKP upgrade by descending delta_VoI / delta_cost_usd8.
    upgrades.sort(key=lambda t: (t[0], t[1], t[3]), reverse=True)
    reserved = 0
    for _, _, idx, tid, dc, frm, to in upgrades:
        if chosen[idx] == frm:
            reserve_key = f"mckp:{idx}:{tid}:{to}"
            if wallet.reserve(reserve_key, dc, pool="primary"):
                chosen[idx] = to
                reserved += dc

    total_loss = sum(
        (expected_loss(r, a, action_profiles=profiles, l_silent=l_silent, l_gap=l_gap) for r, a in zip(regions, chosen)),
        Decimal("0"),
    )
    bundles = _build_blind_bundles(regions, chosen, max_per_sheet=max_per_sheet)
    return RoutingPlan(
        decisions={r.target_id: a for r, a in zip(regions, chosen)},
        bundles=tuple(bundles),
        reserved_primary_usd8=reserved,
        total_expected_loss=total_loss,
        algorithm="voi_mckp_2pass",
        wallet_summary=wallet.summary(),
    )


class AdpHtPacer:
    """Streaming online budget-pacing fallback (ADP-HT) for 500+ page documents."""

    def __init__(
        self,
        wallet: USD8Wallet,
        *,
        expected_regions: int,
        allowed_actions: Sequence[str] = ("contact_sheet_cheap", "two_scale_strong"),
        action_profiles: Mapping[str, ActionProfile] | None = None,
        lam_init: float = 1e-4,
        lam_min: float = 1e-7,
        lam_max: float = 1e-1,
        eta: float = 0.25,
        g_lb: float = -1.0,
        g_ub: float = 2.0,
    ) -> None:
        self.wallet = wallet
        self.expected_regions = max(1, int(expected_regions))
        self.allowed_actions = tuple(allowed_actions)
        self.profiles = action_profiles or DEFAULT_ACTIONS
        self.step_budget_usd8 = max(1, wallet.primary_limit_usd8 // self.expected_regions)
        self.lam = lam_init
        self.lam_min = lam_min
        self.lam_max = lam_max
        self.eta = eta
        self.g_lb = g_lb
        self.g_ub = g_ub
        self.seen = 0

    def route_one(self, region: DisputedRegion) -> str:
        self.seen += 1
        acc_loss = expected_loss(region, "accept_local", action_profiles=self.profiles)
        gap_loss = expected_loss(region, "gap_human", action_profiles=self.profiles)
        best_act = "accept_local" if acc_loss <= gap_loss else "gap_human"
        best_obj = float(min(acc_loss, gap_loss))

        for act in _eligible_actions(region, self.allowed_actions):
            cost = self.profiles[act].cost_usd8
            if cost > self.wallet.remaining_usd8("primary"):
                continue
            obj = float(expected_loss(region, act, action_profiles=self.profiles)) + self.lam * cost
            if obj < best_obj:
                best_obj = obj
                best_act = act

        spent = 0
        if best_act not in ("accept_local", "gap_human"):
            cost = self.profiles[best_act].cost_usd8
            if self.wallet.reserve(f"adp:{self.seen}:{region.target_id}", cost, pool="primary"):
                spent = cost
            else:
                best_act = "accept_local" if acc_loss <= gap_loss else "gap_human"

        ratio_err = (spent / self.step_budget_usd8) - 1.0
        clipped_g = max(self.g_lb, min(self.g_ub, ratio_err))
        self.lam = max(self.lam_min, min(self.lam_max, self.lam * math.exp(self.eta * clipped_g)))
        return best_act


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


def _lexeme_matches_candidates(parsed_val: Decimal | None, raw_lexeme: str | None, l1_candidates: Sequence[str]) -> bool:
    for cand in l1_candidates:
        if raw_lexeme is not None and cand.strip() == raw_lexeme.strip():
            return True
        if parsed_val is not None:
            cand_dec = core_parse_decimal(cand)
            if cand_dec is not None and cand_dec == parsed_val:
                return True
    return False


_NORMALIZED_SLOT_KEYS = frozenset({
    "slot_id", "status", "state_4", "decimal", "raw_lexeme",
    "visual_quality", "cell_state", "uncertainty_reason", "gap_reason",
})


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
            "gap", primary["gap_reason"] or "unreadable_gap", "gap", None,
            primary["raw_lexeme"], dict(address), equation_addresses=eq_addrs,
        )
    if primary["state_4"] in ("empty", "absent"):
        return ReconciliationOutcome(
            "accept_state", f"state_{primary['state_4']}", primary["state_4"], None,
            primary["raw_lexeme"], dict(address), equation_addresses=eq_addrs,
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
                "gap", arb["gap_reason"] or "cross_family_conflict", "gap", None,
                p_raw, dict(address), equation_addresses=eq_addrs,
            )

    if arithmetic_status == "mismatch":
        if arb is not None:
            arb_agrees = arb["state_4"] == primary["state_4"] and arb["decimal"] == p_dec
            if p_sharp and arb["visual_quality"] == "sharp" and arb_agrees:
                return ReconciliationOutcome(
                    "accept_verbatim", "source_arithmetic_mismatch", primary["state_4"],
                    p_dec, p_raw, dict(address), source_arithmetic_mismatch=True,
                    equation_addresses=eq_addrs,
                )
            return ReconciliationOutcome(
                "gap", "cross_family_conflict", "gap", None, p_raw, dict(address),
                equation_addresses=eq_addrs,
            )
        if p_sharp and agrees_l1:
            return ReconciliationOutcome(
                "accept_verbatim", "source_arithmetic_mismatch", primary["state_4"],
                p_dec, p_raw, dict(address), source_arithmetic_mismatch=True,
                equation_addresses=eq_addrs,
            )
        return ReconciliationOutcome(
            "gap", "unresolved_disagreement", "gap", None, p_raw, dict(address),
            needs_arbitration=True, equation_addresses=eq_addrs,
        )

    if agrees_l1:
        return ReconciliationOutcome(
            "accept_verified", "blind_agrees_l1", primary["state_4"],
            p_dec, p_raw, dict(address), equation_addresses=eq_addrs,
        )
    if arb is None:
        return ReconciliationOutcome(
            "gap", "unresolved_disagreement", "gap", None, p_raw, dict(address),
            needs_arbitration=True, equation_addresses=eq_addrs,
        )
    a_dec: Decimal | None = arb["decimal"]
    a_raw: str | None = arb["raw_lexeme"]
    a_sharp = arb["visual_quality"] == "sharp"
    if p_sharp and a_sharp and arb["state_4"] == primary["state_4"] and a_dec == p_dec:
        return ReconciliationOutcome(
            "accept_verified", "cross_family_agreement", primary["state_4"],
            p_dec, p_raw, dict(address), equation_addresses=eq_addrs,
        )
    if a_sharp and _lexeme_matches_candidates(a_dec, a_raw, l1_candidates):
        return ReconciliationOutcome(
            "accept_verified", "arbiter_agrees_l1", arb["state_4"],
            a_dec, a_raw, dict(address), equation_addresses=eq_addrs,
        )
    return ReconciliationOutcome(
        "gap", "cross_family_conflict", "gap", None, p_raw, dict(address),
        equation_addresses=eq_addrs,
    )
