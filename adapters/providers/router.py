"""Thread-safe QuotaTracker and fail-closed AgentRouter with D15 cross-family guards."""

from __future__ import annotations

from dataclasses import dataclass
import threading
from typing import Any

from adapters.providers.config import AgentConfigBundle
from adapters.providers.drivers.registry import DriverRegistry
from adapters.providers.models import (
    AgentKind,
    AgentProfile,
    CostTier,
    MediaArtifact,
    PrivacyTier,
    SelectionPolicy,
)


class QuotaTracker:
    """Thread-safe atomic launch quota counter per profile_id."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._used: dict[str, int] = {}

    def used(self, profile_id: str) -> int:
        with self._lock:
            return self._used.get(profile_id, 0)

    def try_reserve(self, profile_id: str, max_calls: int) -> bool:
        with self._lock:
            cur = self._used.get(profile_id, 0)
            if cur >= max_calls:
                return False
            self._used[profile_id] = cur + 1
            return True

    def reset(self, profile_id: str | None = None) -> None:
        with self._lock:
            if profile_id is None:
                self._used.clear()
            else:
                self._used.pop(profile_id, None)


@dataclass(frozen=True)
class SelectionDecision:
    profile: AgentProfile | None
    failure_status: str | None
    rejections: tuple[tuple[str, str], ...] = ()

    @property
    def ok(self) -> bool:
        return self.profile is not None


class AgentRouter:
    """Selects an eligible profile deterministically with zero silent failover from quarantine."""

    def __init__(
        self,
        bundle: AgentConfigBundle,
        drivers: DriverRegistry,
        *,
        quota: QuotaTracker | None = None,
        identity_monitor: Any = None,
    ) -> None:
        self.bundle = bundle
        self.drivers = drivers
        self.quota = quota if quota is not None else QuotaTracker()
        self.identity_monitor = identity_monitor

    def _is_quarantined(self, profile: AgentProfile) -> bool:
        if self.identity_monitor is None:
            return False
        fn = getattr(self.identity_monitor, "is_quarantined", None)
        if callable(fn):
            if fn(profile.profile_id) or fn(profile.driver):
                return True
        quarantined = getattr(self.identity_monitor, "quarantined_routes", None)
        if quarantined and (profile.profile_id in quarantined or profile.driver in quarantined):
            return True
        return False

    def _candidates(self, task_id: str, policy: SelectionPolicy) -> list[str]:
        if policy.preferred_profile:
            return [policy.preferred_profile]
        route = self.bundle.task_routes.get(task_id)
        if route is not None and route.candidates:
            return list(route.candidates)
        if self.bundle.preferred_agent in self.bundle.profiles:
            ordered = [self.bundle.preferred_agent]
            for pid, prof in sorted(self.bundle.profiles.items(), key=lambda kv: (kv[1].priority, kv[0])):
                if pid not in ordered:
                    ordered.append(pid)
            return ordered
        return [pid for pid, _ in sorted(self.bundle.profiles.items(), key=lambda kv: (kv[1].priority, kv[0]))]

    def _check_profile(
        self,
        profile: AgentProfile,
        task_id: str,
        artifact: MediaArtifact,
        policy: SelectionPolicy,
    ) -> str | None:
        if profile.profile_id in self.bundle.disabled_tools or profile.driver in self.bundle.disabled_tools:
            return "hard_disabled"
        if profile.kind in (AgentKind.CLI.value, AgentKind.HTTP.value) and not self.bundle.agent_grant:
            return "agent_grant_denied"
        err = profile.validate()
        if err is not None:
            return err
        if profile.profile_id in policy.exclude_profiles:
            return "excluded_profile"
        if profile.model_family.casefold() in {f.casefold() for f in policy.exclude_model_families}:
            return "excluded_model_family"
        route = self.bundle.task_routes.get(task_id)
        max_priv = policy.max_privacy_tier
        if max_priv is None and route is not None and route.max_privacy_tier:
            max_priv = PrivacyTier(route.max_privacy_tier)
        if max_priv is not None and PrivacyTier(profile.privacy_tier).rank() > max_priv.rank():
            return "privacy_tier_exceeded"
        max_cost = policy.max_cost_tier
        if max_cost is None and route is not None and route.max_cost_tier:
            max_cost = CostTier(route.max_cost_tier)
        if max_cost is not None and CostTier(profile.cost_tier).rank() > max_cost.rank():
            return "cost_tier_exceeded"
        if profile.capabilities and task_id not in profile.capabilities:
            return "capability_missing"
        if (policy.require_multi_image or len(artifact.images) > 1) and not profile.input_limits.supports_multi_image:
            return "multi_image_unsupported"
        if policy.require_direct_pdf and not profile.input_limits.supports_direct_pdf:
            return "direct_pdf_unsupported"
        if self._is_quarantined(profile):
            return "route_quarantined"
        if self.quota.used(profile.profile_id) >= profile.max_calls_per_run:
            return "quota_exceeded"
        try:
            driver = self.drivers.get(profile.driver)
        except KeyError:
            return "driver_unregistered"
        avail, avail_reason = driver.is_available(profile)
        if not avail:
            return avail_reason or "unavailable"
        return None

    def select(
        self,
        task_id: str,
        artifact: MediaArtifact,
        constraints: SelectionPolicy | None = None,
    ) -> SelectionDecision:
        policy = constraints if constraints is not None else SelectionPolicy()
        candidates = self._candidates(task_id, policy)
        rejections: list[tuple[str, str]] = []

        for idx, pid in enumerate(candidates):
            prof = self.bundle.profiles.get(pid)
            if prof is None:
                rejections.append((pid, "unknown_profile"))
                continue
            reason = self._check_profile(prof, task_id, artifact, policy)
            if reason is None:
                return SelectionDecision(profile=prof, failure_status=None, rejections=tuple(rejections))
            rejections.append((pid, reason))
            # Threat 8: never silently fail over away from a quarantined explicit/primary route.
            if reason == "route_quarantined" and (policy.preferred_profile == pid or idx == 0):
                return SelectionDecision(
                    profile=None,
                    failure_status="ROUTE_QUARANTINED",
                    rejections=tuple(rejections),
                )

        reasons = {r for _, r in rejections}
        if not rejections:
            status = "NO_ELIGIBLE_AGENT"
        elif "route_quarantined" in reasons:
            status = "ROUTE_QUARANTINED"
        elif reasons <= {"disabled", "hard_disabled", "agent_grant_denied"}:
            status = "DISABLED"
        elif reasons == {"quota_exceeded"}:
            status = "QUOTA_EXCEEDED"
        elif reasons <= {"agy_binary_not_found", "codex_binary_not_found", "gpu_unavailable", "unavailable"}:
            status = "ENGINE_UNAVAILABLE"
        else:
            status = "NO_ELIGIBLE_AGENT"
        return SelectionDecision(profile=None, failure_status=status, rejections=tuple(rejections))
