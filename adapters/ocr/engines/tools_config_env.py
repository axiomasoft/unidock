"""Declarative environment variable loader for ToolsConfig (tools-config/1 and tools-config/2)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
import os
from pathlib import Path
from typing import Any

from adapters.ocr.contracts.cascade import CascadeScheme
from adapters.ocr.engines.synthesis_config import SynthesisConfig
from adapters.providers.config import apply_env_overrides

_TRUE_VALS = frozenset({"1", "true", "yes", "on"})
_FALSE_VALS = frozenset({"0", "false", "no", "off"})


@dataclass(frozen=True)
class ToolEnvSpec:
    """Declarative mapping from a ToolsConfig field name to its FS_TOOL_* env vars."""

    field_name: str
    enabled_keys: tuple[str, ...] = ()
    model_key: str | None = None
    endpoint_key: str | None = None
    hosts_key: str | None = None
    timeout_key: str | None = None
    max_calls_key: str | None = None
    auth_home_key: str | None = None
    inherit_agent_limits: bool = False


TOOL_ENV_SPECS: tuple[ToolEnvSpec, ...] = (
    ToolEnvSpec("tesseract", enabled_keys=("FS_TOOL_TESSERACT_ENABLED",)),
    ToolEnvSpec("paddle", enabled_keys=("FS_TOOL_PADDLE_ENABLED",)),
    ToolEnvSpec("multitask_critic_v2", enabled_keys=("FS_TOOL_MULTITASK_CRITIC_V2_ENABLED",)),
    ToolEnvSpec(
        "vlm_gpu",
        enabled_keys=("FS_TOOL_VLM_GPU_ENABLED", "FS_GPU_ENABLED"),
        model_key="FS_TOOL_VLM_GPU_MODEL",
        endpoint_key="FS_TOOL_VLM_GPU_ENDPOINT",
        timeout_key="FS_TOOL_VLM_GPU_TIMEOUT_S",
    ),
    ToolEnvSpec(
        "paddleocr_vl",
        enabled_keys=("FS_TOOL_PADDLEOCR_VL_ENABLED",),
        model_key="FS_TOOL_PADDLEOCR_VL_MODEL",
        endpoint_key="FS_TOOL_PADDLEOCR_VL_ENDPOINT",
        timeout_key="FS_TOOL_PADDLEOCR_VL_TIMEOUT_S",
    ),
    ToolEnvSpec(
        "deepseek_ocr_2",
        enabled_keys=("FS_TOOL_DEEPSEEK_OCR_ENABLED",),
        endpoint_key="FS_TOOL_DEEPSEEK_OCR_ENDPOINT",
        timeout_key="FS_TOOL_DEEPSEEK_OCR_TIMEOUT_S",
    ),
    ToolEnvSpec(
        "agy",
        enabled_keys=("FS_TOOL_AGY_ENABLED",),
        model_key="FS_TOOL_AGY_MODEL",
        auth_home_key="FS_TOOL_AGY_AUTH_HOME",
        timeout_key="FS_TOOL_AGY_TIMEOUT_S",
        max_calls_key="FS_TOOL_AGY_MAX_CALLS_PER_RUN",
        inherit_agent_limits=True,
    ),
    ToolEnvSpec(
        "codex",
        enabled_keys=("FS_TOOL_CODEX_ENABLED",),
        model_key="FS_TOOL_CODEX_MODEL",
        auth_home_key="FS_TOOL_CODEX_AUTH_HOME",
        timeout_key="FS_TOOL_CODEX_TIMEOUT_S",
        max_calls_key="FS_TOOL_CODEX_MAX_CALLS_PER_RUN",
        inherit_agent_limits=True,
    ),
    ToolEnvSpec(
        "openai_responses",
        enabled_keys=("FS_TOOL_OPENAI_ENABLED",),
        endpoint_key="FS_TOOL_OPENAI_ENDPOINT",
        hosts_key="FS_TOOL_OPENAI_HOSTS",
        model_key="FS_TOOL_OPENAI_MODEL",
    ),
    ToolEnvSpec(
        "anthropic",
        enabled_keys=("FS_TOOL_ANTHROPIC_ENABLED",),
        endpoint_key="FS_TOOL_ANTHROPIC_ENDPOINT",
        hosts_key="FS_TOOL_ANTHROPIC_HOSTS",
        model_key="FS_TOOL_ANTHROPIC_MODEL",
    ),
    ToolEnvSpec(
        "compatible_vllm",
        enabled_keys=("FS_TOOL_VLLM_ENABLED",),
        endpoint_key="FS_TOOL_VLLM_ENDPOINT",
        hosts_key="FS_TOOL_VLLM_HOSTS",
        model_key="FS_TOOL_VLLM_MODEL",
    ),
)


def parse_bool(raw: str | bool) -> bool:
    if isinstance(raw, bool):
        return raw
    norm = str(raw).strip().lower()
    if norm in _TRUE_VALS:
        return True
    if norm in _FALSE_VALS:
        return False
    raise ValueError(f"invalid_bool:{raw}")


def _split_hosts(raw: str) -> tuple[str, ...]:
    return tuple(h.strip() for h in raw.split(",") if h.strip())


def _opt_bool(env: Mapping[str, str], key: str, current: bool) -> bool:
    return parse_bool(env[key]) if key in env else current


def _opt_float(env: Mapping[str, str], key: str | None, current: float) -> float:
    return float(env[key]) if (key and key in env and env[key].strip()) else current


def _opt_int(env: Mapping[str, str], key: str | None, current: int) -> int:
    return int(env[key]) if (key and key in env and env[key].strip()) else current


def _opt_str(env: Mapping[str, str], key: str | None, current: str) -> str:
    return env[key].strip() if (key and key in env) else current


def _opt_opt_str(env: Mapping[str, str], key: str | None, current: str | None) -> str | None:
    if not key or key not in env:
        return current
    return env[key].strip() or None


def _apply_tool_env(
    current: Any,
    spec: ToolEnvSpec,
    env: Mapping[str, str],
    *,
    agent_timeout: float,
    agent_calls: int,
) -> Any:
    changes: dict[str, Any] = {}
    for k in spec.enabled_keys:
        if k in env:
            changes["enabled"] = parse_bool(env[k])
            break
    if spec.model_key:
        changes["model"] = _opt_str(env, spec.model_key, current.model)
    if spec.endpoint_key:
        changes["endpoint"] = _opt_opt_str(env, spec.endpoint_key, current.endpoint)
    if spec.hosts_key and spec.hosts_key in env:
        changes["allowed_hosts"] = _split_hosts(env[spec.hosts_key])
    if spec.auth_home_key:
        changes["auth_home"] = _opt_opt_str(env, spec.auth_home_key, current.auth_home)
    if spec.timeout_key:
        base_timeout = agent_timeout if spec.inherit_agent_limits else current.timeout_s
        changes["timeout_s"] = _opt_float(env, spec.timeout_key, base_timeout)
    if spec.max_calls_key:
        base_calls = agent_calls if spec.inherit_agent_limits else current.max_calls_per_run
        changes["max_calls_per_run"] = _opt_int(env, spec.max_calls_key, base_calls)
    return replace(current, **changes) if changes else current


def load_tools_config_from_env(cls: type[Any], environ: Mapping[str, str] | None = None) -> Any:
    """Load ToolsConfig from optional FS_TOOLS_CONFIG file plus declarative FS_TOOL_* env overrides."""
    env = os.environ if environ is None else environ
    cfg = cls()
    cfg_file = env.get("FS_TOOLS_CONFIG")
    if cfg_file:
        p = Path(cfg_file)
        if not p.is_absolute():
            raise ValueError("FS_TOOLS_CONFIG_must_be_absolute")
        cfg = cls.from_file(p)

    scheme = CascadeScheme(_opt_str(env, "FS_CASCADE_SCHEME", cfg.cascade_scheme.value))
    preferred_agent = _opt_str(env, "FS_AGENT_ROUTE", cfg.preferred_agent)
    preferred_gpu = _opt_str(env, "FS_GPU_ENGINE", cfg.preferred_gpu_engine)
    agent_timeout = _opt_float(env, "FS_AGENT_TIMEOUT_S", cfg.agy.timeout_s)
    agent_calls = _opt_int(env, "FS_AGENT_MAX_CALLS_PER_RUN", cfg.agy.max_calls_per_run)
    synthesis = SynthesisConfig.from_env(env, base=cfg.synthesis)
    agent_grant = _opt_bool(env, "FS_AGENT_GRANT", cfg.agent_grant)

    updated_bundle = None
    if cfg.config_schema == "tools-config/2" and cfg.agent_bundle is not None:
        base_bundle = replace(
            cfg.agent_bundle,
            preferred_agent=preferred_agent,
            agent_grant=agent_grant,
            disabled_tools=frozenset(synthesis.disabled_tools),
        )
        updated_bundle = apply_env_overrides(base_bundle, env)
        preferred_agent = updated_bundle.preferred_agent

    tool_updates = {
        spec.field_name: _apply_tool_env(
            getattr(cfg, spec.field_name),
            spec,
            env,
            agent_timeout=agent_timeout,
            agent_calls=agent_calls,
        )
        for spec in TOOL_ENV_SPECS
    }
    return cls(
        **tool_updates,
        pdf_ocr_enabled=_opt_bool(env, "FS_TOOL_PDF_OCR_ENABLED", cfg.pdf_ocr_enabled),
        physical_deletion_enabled=_opt_bool(
            env, "FS_TOOL_PHYSICAL_DELETION_ENABLED", cfg.physical_deletion_enabled
        ),
        cascade_scheme=scheme,
        agent_grant=agent_grant,
        preferred_agent=preferred_agent,
        preferred_gpu_engine=preferred_gpu,
        synthesis=synthesis,
        config_schema=cfg.config_schema,
        agent_bundle=updated_bundle,
    )
