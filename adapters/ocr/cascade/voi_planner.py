"""2-Pass VoI-MCKP planner, action profiles, expected asymmetric loss, and Blind-First bundles."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from adapters.ocr.cascade.evidence import assert_no_forbidden_keys, som_tag
from adapters.ocr.cascade.packing import CONTACT_SHEET_MAX_CROP_WIDTH, CONTACT_SHEET_MAX_SLOTS
from adapters.providers.billing import USD8Wallet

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
    pi_ext: Decimal = Decimal("1")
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
    return (Decimal("1") + Decimal("9") * region.eq_centrality + Decimal("2") * region.magnitude_score) * region.pi_ext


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
    cs_queue = [r for r, a in zip(regions, chosen, strict=False) if a == "contact_sheet_cheap"]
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

    for r, a in zip(regions, chosen, strict=False):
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


def _convex_hull_upgrades(
    idx: int,
    r: DisputedRegion,
    base_act: str,
    allowed_actions: Sequence[str],
    profiles: Mapping[str, ActionProfile],
    *,
    l_silent: Decimal,
    l_gap: Decimal,
) -> tuple[list[tuple[Decimal, int, str]], list[tuple[Decimal, int, int, str, int, str, str]]]:
    base_loss = expected_loss(r, base_act, action_profiles=profiles, l_silent=l_silent, l_gap=l_gap)
    pts: list[tuple[int, Decimal, str]] = [(0, Decimal("0"), base_act)]
    free_up: list[tuple[Decimal, int, str]] = []
    for act in _eligible_actions(r, allowed_actions):
        prof = profiles[act]
        gain = base_loss - expected_loss(r, act, action_profiles=profiles, l_silent=l_silent, l_gap=l_gap)
        if gain <= 0:
            continue
        if prof.cost_usd8 == 0:
            free_up.append((gain, idx, act))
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
    paid_up: list[tuple[Decimal, int, int, str, int, str, str]] = []
    for j in range(1, len(hull)):
        dc = hull[j][0] - hull[j - 1][0]
        dg = hull[j][1] - hull[j - 1][1]
        if dc > 0 and dg > 0:
            paid_up.append((dg / Decimal(dc), -r.page, idx, r.target_id, dc, hull[j - 1][2], hull[j][2]))
    return free_up, paid_up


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
    chosen = [
        "accept_local"
        if expected_loss(r, "accept_local", action_profiles=profiles, l_silent=l_silent, l_gap=l_gap)
        <= expected_loss(r, "gap_human", action_profiles=profiles, l_silent=l_silent, l_gap=l_gap)
        else "gap_human"
        for r in regions
    ]
    upgrades: list[tuple[Decimal, int, int, str, int, str, str]] = []
    free_upgrades: list[tuple[Decimal, int, str]] = []
    for idx, r in enumerate(regions):
        fu, pu = _convex_hull_upgrades(idx, r, chosen[idx], allowed_actions, profiles, l_silent=l_silent, l_gap=l_gap)
        free_upgrades.extend(fu)
        upgrades.extend(pu)

    free_upgrades.sort(key=lambda t: (t[0], -t[1]), reverse=True)
    for _, idx, act in free_upgrades:
        if chosen[idx] in ("accept_local", "gap_human"):
            chosen[idx] = act

    upgrades.sort(key=lambda t: (t[0], t[1], t[3]), reverse=True)
    reserved = 0
    for _, _, idx, tid, dc, frm, to in upgrades:
        if chosen[idx] == frm and wallet.reserve(f"mckp:{idx}:{tid}:{to}", dc, pool="primary"):
            chosen[idx] = to
            reserved += dc

    total_loss = sum(
        (
            expected_loss(r, a, action_profiles=profiles, l_silent=l_silent, l_gap=l_gap)
            for r, a in zip(regions, chosen, strict=False)
        ),
        Decimal("0"),
    )
    return RoutingPlan(
        decisions={r.target_id: a for r, a in zip(regions, chosen, strict=False)},
        bundles=tuple(_build_blind_bundles(regions, chosen, max_per_sheet=max_per_sheet)),
        reserved_primary_usd8=reserved,
        total_expected_loss=total_loss,
        algorithm="voi_mckp_2pass",
        wallet_summary=wallet.summary(),
    )


__all__ = [
    "DEFAULT_ACTIONS",
    "LOSS_EXACT",
    "LOSS_GAP",
    "LOSS_MINOR",
    "LOSS_OVERRIDE",
    "LOSS_SILENT",
    "ActionProfile",
    "DisputedRegion",
    "RoutingPlan",
    "_build_blind_bundles",
    "_eligible_actions",
    "criticality_weight",
    "expected_loss",
    "plan_voi_mckp",
]
