"""Thread-safe QuotaTracker and fail-closed AgentRouter with D15 cross-family guards."""

from __future__ import annotations

from dataclasses import dataclass
import threading

from adapters.providers.config import AgentConfigBundle
from adapters.providers.drivers.registry import DriverRegistry
from adapters.providers.models import (
    AgentKind,
    AgentProfile,
    AvailabilityState,
    CostTier,
    IdentityMonitorPort,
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
        identity_monitor: IdentityMonitorPort | None = None,
    ) -> None:
        if identity_monitor is not None and not isinstance(identity_monitor, IdentityMonitorPort):
            raise TypeError("invalid_identity_monitor_port")
        self.bundle = bundle
        self.drivers = drivers
        self.quota = quota if quota is not None else QuotaTracker()
        self.identity_monitor: IdentityMonitorPort | None = identity_monitor

    def _is_quarantined(self, profile: AgentProfile) -> bool:
        if self.identity_monitor is None:
            return False
        return self.identity_monitor.is_quarantined(profile.profile_id) or self.identity_monitor.is_quarantined(
            profile.driver
        )

    def _candidates(self, task_id: str, policy: SelectionPolicy) -> list[str]:
        if policy.preferred_profile:
            return [policy.preferred_profile]
        route = self.bundle.task_routes.get(task_id)
        if route is not None and route.candidates:
            return list(route.candidates)
        ordered = [pid for pid, _ in sorted(self.bundle.profiles.items(), key=lambda kv: (kv[1].priority, kv[0]))]
        if self.bundle.preferred_agent in self.bundle.profiles:
            return [self.bundle.preferred_agent, *(pid for pid in ordered if pid != self.bundle.preferred_agent)]
        return ordered

    def _check_policy_constraints(
        self,
        profile: AgentProfile,
        task_id: str,
        artifact: MediaArtifact,
        policy: SelectionPolicy,
    ) -> str | None:
        if profile.profile_id in policy.exclude_profiles:
            return "excluded_profile"
        if profile.model_family.casefold() in {f.casefold() for f in policy.exclude_model_families}:
            return "excluded_model_family"
        route = self.bundle.task_routes.get(task_id)
        max_priv = policy.max_privacy_tier or (
            PrivacyTier(route.max_privacy_tier) if route is not None and route.max_privacy_tier else None
        )
        if max_priv is not None and PrivacyTier(profile.privacy_tier).rank() > max_priv.rank():
            return "privacy_tier_exceeded"
        max_cost = policy.max_cost_tier or (
            CostTier(route.max_cost_tier) if route is not None and route.max_cost_tier else None
        )
        if max_cost is not None and CostTier(profile.cost_tier).rank() > max_cost.rank():
            return "cost_tier_exceeded"
        if profile.capabilities and task_id not in profile.capabilities:
            return "capability_missing"
        if (policy.require_multi_image or len(artifact.images) > 1) and not profile.input_limits.supports_multi_image:
            return "multi_image_unsupported"
        if policy.require_direct_pdf and not profile.input_limits.supports_direct_pdf:
            return "direct_pdf_unsupported"
        return None

    def _check_profile(
        self,
        profile: AgentProfile,
        task_id: str,
        artifact: MediaArtifact,
        policy: SelectionPolicy,
    ) -> tuple[str | None, str | None]:
        if profile.profile_id in self.bundle.disabled_tools or profile.driver in self.bundle.disabled_tools:
            return "hard_disabled", "disabled"
        if profile.kind in (AgentKind.CLI.value, AgentKind.HTTP.value) and not self.bundle.agent_grant:
            return "agent_grant_denied", "disabled"
        err = profile.validate()
        if err is not None:
            return err, ("disabled" if err == "disabled" else "ineligible")
        policy_err = self._check_policy_constraints(profile, task_id, artifact, policy)
        if policy_err is not None:
            return policy_err, "ineligible"
        if self._is_quarantined(profile):
            return "route_quarantined", "quarantined"
        if self.quota.used(profile.profile_id) >= profile.max_calls_per_run:
            return "quota_exceeded", "quota"
        try:
            driver = self.drivers.get(profile.driver)
        except KeyError:
            return "driver_unregistered", "ineligible"
        avail = driver.check_availability(profile)
        if not avail.available:
            cat = "unavailable" if avail.state == AvailabilityState.UNAVAILABLE else "ineligible"
            return avail.reason or "unavailable", cat
        return None, None

    def select(
        self,
        task_id: str,
        artifact: MediaArtifact,
        constraints: SelectionPolicy | None = None,
    ) -> SelectionDecision:
        policy = constraints if constraints is not None else SelectionPolicy()
        candidates = self._candidates(task_id, policy)
        rejections: list[tuple[str, str]] = []
        categories: set[str] = set()

        for idx, pid in enumerate(candidates):
            prof = self.bundle.profiles.get(pid)
            if prof is None:
                rejections.append((pid, "unknown_profile"))
                categories.add("ineligible")
                continue
            reason, cat = self._check_profile(prof, task_id, artifact, policy)
            if reason is None:
                return SelectionDecision(profile=prof, failure_status=None, rejections=tuple(rejections))
            rejections.append((pid, reason))
            categories.add(cat or "ineligible")
            # Threat 8: never silently fail over away from a quarantined explicit/primary route.
            if cat == "quarantined" and (policy.preferred_profile == pid or idx == 0):
                return SelectionDecision(profile=None, failure_status="ROUTE_QUARANTINED", rejections=tuple(rejections))

        if not rejections:
            status = "NO_ELIGIBLE_AGENT"
        elif "quarantined" in categories:
            status = "ROUTE_QUARANTINED"
        elif categories == {"disabled"}:
            status = "DISABLED"
        elif categories == {"quota"}:
            status = "QUOTA_EXCEEDED"
        elif categories == {"unavailable"}:
            status = "ENGINE_UNAVAILABLE"
        else:
            status = "NO_ELIGIBLE_AGENT"
        return SelectionDecision(profile=None, failure_status=status, rejections=tuple(rejections))
