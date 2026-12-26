"""Environment variable loader for ToolsConfig (supports tools-config/1 and tools-config/2)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
import os
from pathlib import Path
from typing import Any

from adapters.ocr.contracts.cascade import CascadeScheme
from adapters.ocr.engines.synthesis_config import SynthesisConfig
from adapters.providers.config import apply_env_overrides

_TRUE_VALS = frozenset({"1", "true", "yes", "on"})
_FALSE_VALS = frozenset({"0", "false", "no", "off"})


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


def load_tools_config_from_env(cls: type[Any], environ: Mapping[str, str] | None = None) -> Any:
    env = os.environ if environ is None else environ
    cfg = cls()
    cfg_file = env.get("FS_TOOLS_CONFIG")
    if cfg_file:
        p = Path(cfg_file)
        if not p.is_absolute():
            raise ValueError("FS_TOOLS_CONFIG_must_be_absolute")
        cfg = cls.from_file(p)

    def opt_bool(key: str, current: bool) -> bool:
        return parse_bool(env[key]) if key in env else current

    def opt_float(key: str, current: float) -> float:
        return float(env[key]) if key in env and env[key].strip() else current

    def opt_int(key: str, current: int) -> int:
        return int(env[key]) if key in env and env[key].strip() else current

    def opt_str(key: str, current: str) -> str:
        return env[key].strip() if key in env else current

    def opt_opt_str(key: str, current: str | None) -> str | None:
        if key not in env:
            return current
        val = env[key].strip()
        return val or None

    vlm_env_enabled = cfg.vlm_gpu.enabled
    if "FS_TOOL_VLM_GPU_ENABLED" in env:
        vlm_env_enabled = parse_bool(env["FS_TOOL_VLM_GPU_ENABLED"])
    elif "FS_GPU_ENABLED" in env:
        vlm_env_enabled = parse_bool(env["FS_GPU_ENABLED"])

    ds_env_enabled = opt_bool("FS_TOOL_DEEPSEEK_OCR_ENABLED", cfg.deepseek_ocr_2.enabled)
    pv_env_enabled = opt_bool("FS_TOOL_PADDLEOCR_VL_ENABLED", cfg.paddleocr_vl.enabled)

    scheme = CascadeScheme(opt_str("FS_CASCADE_SCHEME", cfg.cascade_scheme.value))
    preferred_agent = opt_str("FS_AGENT_ROUTE", cfg.preferred_agent)
    preferred_gpu = opt_str("FS_GPU_ENGINE", cfg.preferred_gpu_engine)
    agent_timeout = opt_float("FS_AGENT_TIMEOUT_S", cfg.agy.timeout_s)
    agent_calls = opt_int("FS_AGENT_MAX_CALLS_PER_RUN", cfg.agy.max_calls_per_run)
    synthesis = SynthesisConfig.from_env(env, base=cfg.synthesis)
    agent_grant = opt_bool("FS_AGENT_GRANT", cfg.agent_grant)

    updated_bundle = (
        apply_env_overrides(
            replace(
                cfg.agent_bundle,
                preferred_agent=preferred_agent,
                agent_grant=agent_grant,
                disabled_tools=frozenset(synthesis.disabled_tools),
            ),
            env,
        )
        if cfg.config_schema == "tools-config/2" and cfg.agent_bundle is not None
        else None
    )

    return cls(
        tesseract=replace(cfg.tesseract, enabled=opt_bool("FS_TOOL_TESSERACT_ENABLED", cfg.tesseract.enabled)),
        paddle=replace(cfg.paddle, enabled=opt_bool("FS_TOOL_PADDLE_ENABLED", cfg.paddle.enabled)),
        multitask_critic_v2=replace(
            cfg.multitask_critic_v2,
            enabled=opt_bool("FS_TOOL_MULTITASK_CRITIC_V2_ENABLED", cfg.multitask_critic_v2.enabled),
        ),
        vlm_gpu=replace(
            cfg.vlm_gpu,
            enabled=vlm_env_enabled,
            model=opt_str("FS_TOOL_VLM_GPU_MODEL", cfg.vlm_gpu.model),
            endpoint=opt_opt_str("FS_TOOL_VLM_GPU_ENDPOINT", cfg.vlm_gpu.endpoint),
            timeout_s=opt_float("FS_TOOL_VLM_GPU_TIMEOUT_S", cfg.vlm_gpu.timeout_s),
        ),
        paddleocr_vl=replace(
            cfg.paddleocr_vl,
            enabled=pv_env_enabled,
            model=opt_str("FS_TOOL_PADDLEOCR_VL_MODEL", cfg.paddleocr_vl.model),
            endpoint=opt_opt_str("FS_TOOL_PADDLEOCR_VL_ENDPOINT", cfg.paddleocr_vl.endpoint),
            timeout_s=opt_float("FS_TOOL_PADDLEOCR_VL_TIMEOUT_S", cfg.paddleocr_vl.timeout_s),
        ),
        deepseek_ocr_2=replace(
            cfg.deepseek_ocr_2,
            enabled=ds_env_enabled,
            endpoint=opt_opt_str("FS_TOOL_DEEPSEEK_OCR_ENDPOINT", cfg.deepseek_ocr_2.endpoint),
            timeout_s=opt_float("FS_TOOL_DEEPSEEK_OCR_TIMEOUT_S", cfg.deepseek_ocr_2.timeout_s),
        ),
        agy=replace(
            cfg.agy,
            enabled=opt_bool("FS_TOOL_AGY_ENABLED", cfg.agy.enabled),
            model=opt_str("FS_TOOL_AGY_MODEL", cfg.agy.model),
            auth_home=opt_opt_str("FS_TOOL_AGY_AUTH_HOME", cfg.agy.auth_home),
            timeout_s=opt_float("FS_TOOL_AGY_TIMEOUT_S", agent_timeout),
            max_calls_per_run=opt_int("FS_TOOL_AGY_MAX_CALLS_PER_RUN", agent_calls),
        ),
        codex=replace(
            cfg.codex,
            enabled=opt_bool("FS_TOOL_CODEX_ENABLED", cfg.codex.enabled),
            model=opt_str("FS_TOOL_CODEX_MODEL", cfg.codex.model),
            auth_home=opt_opt_str("FS_TOOL_CODEX_AUTH_HOME", cfg.codex.auth_home),
            timeout_s=opt_float("FS_TOOL_CODEX_TIMEOUT_S", agent_timeout),
            max_calls_per_run=opt_int("FS_TOOL_CODEX_MAX_CALLS_PER_RUN", agent_calls),
        ),
        openai_responses=replace(
            cfg.openai_responses,
            enabled=opt_bool("FS_TOOL_OPENAI_ENABLED", cfg.openai_responses.enabled),
            endpoint=opt_opt_str("FS_TOOL_OPENAI_ENDPOINT", cfg.openai_responses.endpoint),
            allowed_hosts=_split_hosts(env["FS_TOOL_OPENAI_HOSTS"])
            if "FS_TOOL_OPENAI_HOSTS" in env
            else cfg.openai_responses.allowed_hosts,
            model=opt_str("FS_TOOL_OPENAI_MODEL", cfg.openai_responses.model),
        ),
        anthropic=replace(
            cfg.anthropic,
            enabled=opt_bool("FS_TOOL_ANTHROPIC_ENABLED", cfg.anthropic.enabled),
            endpoint=opt_opt_str("FS_TOOL_ANTHROPIC_ENDPOINT", cfg.anthropic.endpoint),
            allowed_hosts=_split_hosts(env["FS_TOOL_ANTHROPIC_HOSTS"])
            if "FS_TOOL_ANTHROPIC_HOSTS" in env
            else cfg.anthropic.allowed_hosts,
            model=opt_str("FS_TOOL_ANTHROPIC_MODEL", cfg.anthropic.model),
        ),
        compatible_vllm=replace(
            cfg.compatible_vllm,
            enabled=opt_bool("FS_TOOL_VLLM_ENABLED", cfg.compatible_vllm.enabled),
            endpoint=opt_opt_str("FS_TOOL_VLLM_ENDPOINT", cfg.compatible_vllm.endpoint),
            allowed_hosts=_split_hosts(env["FS_TOOL_VLLM_HOSTS"])
            if "FS_TOOL_VLLM_HOSTS" in env
            else cfg.compatible_vllm.allowed_hosts,
            model=opt_str("FS_TOOL_VLLM_MODEL", cfg.compatible_vllm.model),
        ),
        pdf_ocr_enabled=opt_bool("FS_TOOL_PDF_OCR_ENABLED", cfg.pdf_ocr_enabled),
        physical_deletion_enabled=opt_bool(
            "FS_TOOL_PHYSICAL_DELETION_ENABLED", cfg.physical_deletion_enabled
        ),
        cascade_scheme=scheme,
        agent_grant=agent_grant,
        preferred_agent=preferred_agent,
        preferred_gpu_engine=preferred_gpu,
        synthesis=synthesis,
        config_schema=cfg.config_schema,
        agent_bundle=updated_bundle,
    )
