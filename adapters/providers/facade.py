"""Single caller entrypoint (AgentFacade) hiding drivers, media prep, schemas, wallet, and monitor."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import itertools
import threading
from typing import Any

from adapters.providers.config import AgentConfigBundle
from adapters.providers.drivers.registry import DriverRegistry, default_driver_registry
from adapters.providers.media import PdfRasterizer, artifact_metadata, prepare_media
from adapters.providers.models import (
    AgentProfile,
    AgentProvenance,
    AgentResponse,
    BudgetWalletPort,
    CostTier,
    IdentityMonitorPort,
    MediaArtifact,
    SelectionPolicy,
)
from adapters.providers.router import AgentRouter, QuotaTracker, SelectionDecision
from adapters.providers.schemas import (
    load_schema,
    project_observation_first_schema,
    project_targets_schema,
)
from adapters.providers.tasks import TaskRegistry, default_task_registry

_DEFAULT_RESERVE_USD8_BY_COST_TIER: Mapping[str, int] = {
    CostTier.FREE_LOCAL.value: 0,
    CostTier.LOW.value: 5_000,
    CostTier.MEDIUM.value: 13_000,
    CostTier.HIGH.value: 50_000,
}
_PRE_EXEC_RELEASE_STATUSES = frozenset({"ENGINE_UNAVAILABLE", "GPU_UNAVAILABLE", "DISABLED", "INVALID_REQUEST"})


@dataclass(frozen=True)
class _FacadeEngineResult:
    engine_id: str
    version: str
    status: str
    observations: tuple[dict[str, Any], ...] = ()
    gaps: tuple[str, ...] = ()
    confidence: float = 0.0
    elapsed_ms: int = 0


class FacadeEngineAdapter:
    """EngineAdapter-compatible bridge wrapping a pinned profile on AgentFacade."""

    max_retries: int = 0

    def __init__(self, facade: "AgentFacade", profile_id: str, *, task_id: str = "observation_first") -> None:
        self._facade = facade
        self.profile_id = profile_id
        self.task_id = task_id
        prof = facade.config.get_profile(profile_id)
        self.route = prof.driver
        self.model_family = prof.model_family
        self.engine_id = profile_id
        self.version = prof.model or f"{profile_id}-unconfigured"

    def run_bundle(
        self,
        bundle: Any,
        *,
        targets: tuple[str, ...] = ("value",),
        response_mode: str = "targets",
    ) -> _FacadeEngineResult:
        eff_task = "observation_first" if response_mode == "observation_first" else self.task_id
        artifact = bundle.to_artifact() if hasattr(bundle, "to_artifact") else bundle
        resp = self._facade.execute(
            eff_task,
            artifact,
            targets=targets,
            constraints=SelectionPolicy(preferred_profile=self.profile_id),
        )
        obs: tuple[dict[str, Any], ...] = ()
        elapsed_ms = 0
        if resp.provenance is not None:
            elapsed_ms = resp.provenance.latency_ms
            obs = (
                {
                    **resp.provenance.to_dict(),
                    "route": resp.provenance.driver,
                    "requested_model": resp.provenance.model,
                    "max_retries": 0,
                    "bundle_id": getattr(bundle, "bundle_id", artifact.artifact_id),
                    "png_sha": getattr(bundle, "png_sha", ""),
                    "address": dict(getattr(bundle, "address", artifact.address)),
                    "answer": resp.data,
                },
            )
        return _FacadeEngineResult(
            engine_id=self.engine_id,
            version=self.version,
            status=resp.status,
            observations=obs,
            gaps=resp.gaps,
            confidence=0.0,
            elapsed_ms=elapsed_ms,
        )


class AgentFacade:
    """Unified zero-crutch facade for task execution across CLI, GPU, and HTTPS agents."""

    max_retries: int = 0

    def __init__(
        self,
        config_bundle: AgentConfigBundle,
        *,
        task_registry: TaskRegistry | None = None,
        driver_registry: DriverRegistry | None = None,
        identity_monitor: IdentityMonitorPort | None = None,
        wallet: BudgetWalletPort | None = None,
        pdf_rasterizer: PdfRasterizer | None = None,
        quota: QuotaTracker | None = None,
        default_reserve_usd8: int | None = None,
    ) -> None:
        if identity_monitor is not None and not isinstance(identity_monitor, IdentityMonitorPort):
            raise TypeError("invalid_identity_monitor_port")
        if wallet is not None and not isinstance(wallet, BudgetWalletPort):
            raise TypeError("invalid_budget_wallet_port")
        self.config = config_bundle
        self.tasks = task_registry if task_registry is not None else default_task_registry()
        self.drivers = driver_registry if driver_registry is not None else default_driver_registry()
        self.identity_monitor: IdentityMonitorPort | None = identity_monitor
        self.wallet: BudgetWalletPort | None = wallet
        self.pdf_rasterizer = pdf_rasterizer
        self.quota = quota if quota is not None else QuotaTracker()
        self._default_reserve_usd8 = default_reserve_usd8
        self._seq_lock = threading.Lock()
        self._attempt_seq = itertools.count(1)
        self.router = AgentRouter(
            self.config,
            self.drivers,
            quota=self.quota,
            identity_monitor=self.identity_monitor,
        )

    def select(
        self,
        task_id: str,
        artifact: MediaArtifact,
        constraints: SelectionPolicy | None = None,
    ) -> SelectionDecision:
        self.tasks.get(task_id)
        return self.router.select(task_id, artifact, constraints)

    def _resolve_schema(
        self,
        task_id: str,
        targets: tuple[str, ...],
    ) -> tuple[dict[str, Any], str]:
        spec = self.tasks.get(task_id)
        raw_doc, schema_sha = load_schema(spec.schema_relpath)
        if spec.response_mode == "observation_first":
            return project_observation_first_schema(targets), schema_sha
        if spec.response_mode == "targets":
            return project_targets_schema(targets), schema_sha
        return raw_doc, schema_sha

    def _next_attempt_id(self, profile_id: str) -> str:
        with self._seq_lock:
            seq = next(self._attempt_seq)
        return f"facade:{profile_id}:{seq}"

    def _reserve_cap_for(self, profile: AgentProfile, reserve_usd8: int | None) -> int:
        if reserve_usd8 is not None:
            return reserve_usd8
        if self._default_reserve_usd8 is not None:
            return self._default_reserve_usd8
        return _DEFAULT_RESERVE_USD8_BY_COST_TIER.get(profile.cost_tier, 13_000)

    def _reconcile_wallet(self, attempt_id: str, cap_usd8: int, resp: AgentResponse) -> None:
        if self.wallet is None:
            return
        if resp.status in _PRE_EXEC_RELEASE_STATUSES:
            self.wallet.release(attempt_id, reason=f"pre_exec:{resp.status.lower()}")
            return
        if resp.status == "TIMEOUT":
            self.wallet.freeze(attempt_id, reason="timeout_unknown_outcome")
            return
        if resp.ok:
            reported_cost = resp.provenance.cost_usd8 if resp.provenance is not None else None
            actual = reported_cost if (type(reported_cost) is int and 0 <= reported_cost <= cap_usd8) else cap_usd8
            self.wallet.settle(attempt_id, actual)
            return
        self.wallet.freeze(attempt_id, reason=f"outcome:{resp.status.lower()}")

    def execute(
        self,
        task_id: str,
        artifact: MediaArtifact,
        *,
        variables: Mapping[str, Any] | None = None,
        targets: tuple[str, ...] = ("value",),
        constraints: SelectionPolicy | None = None,
        reserve_usd8: int | None = None,
        pool: str = "primary",
    ) -> AgentResponse:
        spec = self.tasks.get(task_id)
        rendered_prompt = spec.render_prompt(variables, address=artifact.address)
        decision = self.router.select(task_id, artifact, constraints)
        if not decision.ok or decision.profile is None:
            gaps = tuple(f"{pid}:{reason}" for pid, reason in decision.rejections) or ("no_eligible_agent",)
            return AgentResponse(status=decision.failure_status or "NO_ELIGIBLE_AGENT", gaps=gaps)

        profile = decision.profile
        if not self.quota.try_reserve(profile.profile_id, profile.max_calls_per_run):
            return AgentResponse(status="QUOTA_EXCEEDED", gaps=(f"{profile.profile_id}:quota_exceeded",))

        attempt_id = self._next_attempt_id(profile.profile_id)
        cap_usd8 = self._reserve_cap_for(profile, reserve_usd8)
        if self.wallet is not None and not self.wallet.reserve(attempt_id, cap_usd8, pool=pool):
            return AgentResponse(status="BUDGET_EXCEEDED", gaps=(f"{profile.profile_id}:budget_exceeded",))

        schema_doc, schema_sha = self._resolve_schema(task_id, targets)
        try:
            prepared = prepare_media(
                artifact,
                profile.input_limits,
                task_spec=spec,
                rendered_prompt=rendered_prompt,
                schema_sha=schema_sha,
                pdf_rasterizer=self.pdf_rasterizer,
            )
            driver = self.drivers.get(profile.driver)
        except Exception as exc:
            if self.wallet is not None:
                self.wallet.release(attempt_id, reason=f"pre_dispatch:{type(exc).__name__}")
            return AgentResponse(
                status="INPUT_TOO_LARGE" if "input_too_large" in str(exc) else "INVALID_REQUEST",
                provenance=AgentProvenance(
                    driver=profile.driver,
                    profile_id=profile.profile_id,
                    model=profile.model,
                    model_family=profile.model_family,
                    effort=profile.effort,
                    schema_sha256=schema_sha,
                ),
                gaps=(f"media_prep_failed:{exc}",),
            )

        task_meta = artifact_metadata(artifact, targets)
        # Exactly one dispatch (max_retries=0); never retry or fail over post-dispatch.
        try:
            resp = driver.execute(
                profile,
                spec,
                prepared,
                rendered_prompt,
                schema_doc,
                schema_sha,
                targets=targets,
                task_meta=task_meta,
            )
        except BaseException as exc:
            if self.wallet is not None:
                self.wallet.freeze(attempt_id, reason=f"dispatch_exception:{type(exc).__name__}")
            raise
        self._reconcile_wallet(attempt_id, cap_usd8, resp)
        if self.identity_monitor is not None and resp.provenance is not None:
            self.identity_monitor.record_observation(profile.profile_id, resp.provenance.to_dict())
        return resp

    def as_engine_adapter(
        self,
        profile_id: str,
        *,
        task_id: str = "observation_first",
    ) -> FacadeEngineAdapter:
        return FacadeEngineAdapter(self, profile_id, task_id=task_id)
