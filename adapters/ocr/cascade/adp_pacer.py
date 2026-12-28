"""Streaming online budget-pacing fallback (ADP-HT) for 500+ page documents."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence

from adapters.ocr.cascade.voi_planner import (
    DEFAULT_ACTIONS,
    ActionProfile,
    DisputedRegion,
    _eligible_actions,
    expected_loss,
)
from adapters.providers.billing import USD8Wallet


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


__all__ = ["AdpHtPacer"]
