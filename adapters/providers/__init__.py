"""Public surface of the unified config-driven CLI/VLM/GPU provider layer."""

from adapters.providers.config import (
    AgentConfigBundle,
    BenchmarkCombination,
    TaskRouteSpec,
    apply_env_overrides,
    parse_agent_bundle,
    synthesize_profiles_from_tools,
)
from adapters.providers.drivers import (
    AgentDriver,
    AgyDriver,
    CliDriverBase,
    CodexDriver,
    DriverRegistry,
    HttpVlmDriver,
    LocalGpuVlmDriver,
    default_driver_registry,
)
from adapters.providers.facade import AgentFacade, FacadeEngineAdapter
from adapters.providers.media import PreparedMedia, prepare_media
from adapters.providers.models import (
    AgentKind,
    AgentProfile,
    AgentProvenance,
    AgentResponse,
    CostTier,
    ImageInput,
    InputLimits,
    MediaArtifact,
    PdfPageInput,
    PrivacyTier,
    SelectionPolicy,
)
from adapters.providers.router import AgentRouter, QuotaTracker, SelectionDecision
from adapters.providers.tasks import (
    StrictTemplateFormatter,
    TaskRegistry,
    TaskSpec,
    default_task_registry,
)

__all__ = [
    "AgentConfigBundle",
    "AgentDriver",
    "AgentFacade",
    "AgentKind",
    "AgentProfile",
    "AgentProvenance",
    "AgentResponse",
    "AgentRouter",
    "AgyDriver",
    "BenchmarkCombination",
    "CliDriverBase",
    "CodexDriver",
    "CostTier",
    "DriverRegistry",
    "FacadeEngineAdapter",
    "HttpVlmDriver",
    "ImageInput",
    "InputLimits",
    "LocalGpuVlmDriver",
    "MediaArtifact",
    "PdfPageInput",
    "PreparedMedia",
    "PrivacyTier",
    "QuotaTracker",
    "SelectionDecision",
    "SelectionPolicy",
    "StrictTemplateFormatter",
    "TaskRegistry",
    "TaskRouteSpec",
    "TaskSpec",
    "apply_env_overrides",
    "default_driver_registry",
    "default_task_registry",
    "parse_agent_bundle",
    "prepare_media",
    "synthesize_profiles_from_tools",
]
