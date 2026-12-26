"""Single caller entrypoint (AgentFacade) hiding drivers, media prep, schemas, and prompts."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from adapters.providers.config import AgentConfigBundle
from adapters.providers.drivers.registry import DriverRegistry, default_driver_registry
from adapters.providers.media import PdfRasterizer, artifact_metadata, prepare_media
from adapters.providers.models import (
    AgentProvenance,
    AgentResponse,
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
        identity_monitor: Any = None,
        wallet: Any = None,
        pdf_rasterizer: PdfRasterizer | None = None,
        quota: QuotaTracker | None = None,
    ) -> None:
        self.config = config_bundle
        self.tasks = task_registry if task_registry is not None else default_task_registry()
        self.drivers = driver_registry if driver_registry is not None else default_driver_registry()
        self.identity_monitor = identity_monitor
        self.wallet = wallet
        self.pdf_rasterizer = pdf_rasterizer
        self.quota = quota if quota is not None else QuotaTracker()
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

    def execute(
        self,
        task_id: str,
        artifact: MediaArtifact,
        *,
        variables: Mapping[str, Any] | None = None,
        targets: tuple[str, ...] = ("value",),
        constraints: SelectionPolicy | None = None,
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
        except Exception as exc:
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

        driver = self.drivers.get(profile.driver)
        task_meta = artifact_metadata(artifact, targets)
        # Exactly one dispatch (max_retries=0); never retry or fail over post-dispatch.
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
        if self.identity_monitor is not None and resp.provenance is not None:
            rec_fn = getattr(self.identity_monitor, "record_observation", None)
            if callable(rec_fn):
                rec_fn(profile.profile_id, resp.provenance.to_dict())
        return resp

    def as_engine_adapter(
        self,
        profile_id: str,
        *,
        task_id: str = "observation_first",
    ) -> FacadeEngineAdapter:
        return FacadeEngineAdapter(self, profile_id, task_id=task_id)
