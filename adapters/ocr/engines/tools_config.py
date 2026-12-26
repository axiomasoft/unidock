"""Unified fail-closed per-tool enable/disable configuration (no secrets stored)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
from typing import Any

from adapters.ocr.cascade.cascade import CascadePolicy, CascadeScheme
from adapters.ocr.engines.registry import (
    DeepSeekGpuEngine,
    EngineRegistry,
    MultiTaskCriticV2Engine,
    PaddleEngine,
    TesseractEngine,
    VlmGpuEngine,
    is_forbidden_thinking_model,
)
from adapters.ocr.engines.synthesis_config import SynthesisConfig
from adapters.providers.transports.cli_live import AgyDirectAdapter, CodexDirectAdapter, DirectCliConfig
from adapters.providers.transports.transport import TransportPolicy

_TRUE_VALS = frozenset({"1", "true", "yes", "on"})
_FALSE_VALS = frozenset({"0", "false", "no", "off"})
_TOOL_NAMES = (
    "tesseract",
    "paddle",
    "multitask_critic_v2",
    "vlm_gpu",
    "paddleocr_vl",
    "deepseek_ocr_2",
    "agy",
    "codex",
    "openai_responses",
    "anthropic",
    "compatible_vllm",
)
_GATE_NAMES = ("pdf_ocr_enabled", "physical_deletion_enabled")
_SWITCH_FIELDS = frozenset(
    {"enabled", "model", "endpoint", "allowed_hosts", "timeout_s", "max_calls_per_run", "auth_home"}
)
_TOP_FIELDS = frozenset(
    {
        "schema",
        "cascade_scheme",
        "agent_grant",
        "preferred_agent",
        "preferred_gpu_engine",
        "tools",
        "gates",
        "synthesis",
    }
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


@dataclass(frozen=True)
class ToolSwitch:
    """Explicit ON/OFF switch and non-secret runtime settings for a single tool."""

    enabled: bool = False
    model: str = ""
    endpoint: str | None = None
    allowed_hosts: tuple[str, ...] = ()
    timeout_s: float = 30.0
    max_calls_per_run: int = 16
    auth_home: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ValueError("enabled_must_be_bool")
        if self.timeout_s <= 0 or self.timeout_s > 600:
            raise ValueError("invalid_timeout_s")
        if self.max_calls_per_run < 0:
            raise ValueError("invalid_max_calls_per_run")

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "model": self.model,
            "endpoint": self.endpoint,
            "allowed_hosts": list(self.allowed_hosts),
            "timeout_s": self.timeout_s,
            "max_calls_per_run": self.max_calls_per_run,
            "auth_home": self.auth_home,
        }


def _parse_switch(raw: Any, default: ToolSwitch) -> ToolSwitch:
    if not isinstance(raw, dict):
        raise ValueError("tool_switch_must_be_object")
    unknown = set(raw) - _SWITCH_FIELDS
    if unknown:
        raise ValueError(f"unknown_tool_fields:{sorted(unknown)}")
    hosts_raw = raw.get("allowed_hosts", default.allowed_hosts)
    if not isinstance(hosts_raw, (list, tuple)) or not all(isinstance(h, str) for h in hosts_raw):
        raise ValueError("invalid_allowed_hosts")
    auth_raw = raw.get("auth_home", default.auth_home)
    if auth_raw is not None and not isinstance(auth_raw, str):
        raise ValueError("invalid_auth_home")
    return ToolSwitch(
        enabled=parse_bool(raw.get("enabled", default.enabled)),
        model=str(raw.get("model", default.model)),
        endpoint=raw.get("endpoint", default.endpoint),
        allowed_hosts=tuple(hosts_raw),
        timeout_s=float(raw.get("timeout_s", default.timeout_s)),
        max_calls_per_run=int(raw.get("max_calls_per_run", default.max_calls_per_run)),
        auth_home=auth_raw,
    )


def _split_hosts(raw: str) -> tuple[str, ...]:
    return tuple(h.strip() for h in raw.split(",") if h.strip())


@dataclass(frozen=True)
class ToolsConfig:
    """Unified fail-closed ON/OFF configuration for every unidock engine, agent, and provider."""

    tesseract: ToolSwitch = ToolSwitch()
    paddle: ToolSwitch = ToolSwitch()
    multitask_critic_v2: ToolSwitch = ToolSwitch()
    vlm_gpu: ToolSwitch = ToolSwitch(
        model="Qwen/Qwen3-VL-8B-Instruct",
        endpoint="http://127.0.0.1:8091/v1/ocr",
        timeout_s=30.0,
    )
    paddleocr_vl: ToolSwitch = ToolSwitch(
        model="PaddlePaddle/PaddleOCR-VL-1.8",
        endpoint="http://127.0.0.1:8092/v1/ocr",
        timeout_s=30.0,
    )
    deepseek_ocr_2: ToolSwitch = ToolSwitch(endpoint="http://127.0.0.1:8091/v1/ocr", timeout_s=30.0)
    agy: ToolSwitch = ToolSwitch(timeout_s=120.0, max_calls_per_run=16)
    codex: ToolSwitch = ToolSwitch(timeout_s=120.0, max_calls_per_run=16)
    openai_responses: ToolSwitch = ToolSwitch(timeout_s=30.0)
    anthropic: ToolSwitch = ToolSwitch(timeout_s=30.0)
    compatible_vllm: ToolSwitch = ToolSwitch(timeout_s=30.0)
    pdf_ocr_enabled: bool = False
    physical_deletion_enabled: bool = False
    cascade_scheme: CascadeScheme = CascadeScheme.CPU_ONLY
    agent_grant: bool = False
    preferred_agent: str = "agy"
    preferred_gpu_engine: str = "vlm_gpu"
    synthesis: SynthesisConfig = SynthesisConfig()

    def __post_init__(self) -> None:
        for sw_name in ("vlm_gpu", "paddleocr_vl"):
            model = getattr(self, sw_name).model
            if model and is_forbidden_thinking_model(model):
                raise ValueError(f"thinking_model_forbidden:{sw_name}:{model}")
        for blocked in self.synthesis.disabled_tools:
            if blocked in _TOOL_NAMES and getattr(self, blocked).enabled:
                raise ValueError(f"tool_hard_disabled:{blocked}")

    def get(self, name: str) -> ToolSwitch:
        if name not in _TOOL_NAMES:
            raise ValueError(f"unknown_tool:{name}")
        return getattr(self, name)

    def summary(self) -> dict[str, bool]:
        out = {name: getattr(self, name).enabled for name in _TOOL_NAMES}
        out["pdf_ocr_enabled"] = self.pdf_ocr_enabled
        out["physical_deletion_enabled"] = self.physical_deletion_enabled
        return out

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "tools-config/1",
            "cascade_scheme": self.cascade_scheme.value,
            "agent_grant": self.agent_grant,
            "preferred_agent": self.preferred_agent,
            "preferred_gpu_engine": self.preferred_gpu_engine,
            "synthesis": self.synthesis.to_dict(),
            "tools": {name: getattr(self, name).to_dict() for name in _TOOL_NAMES},
            "gates": {
                "pdf_ocr_enabled": self.pdf_ocr_enabled,
                "physical_deletion_enabled": self.physical_deletion_enabled,
            },
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ToolsConfig":
        if not isinstance(data, Mapping):
            raise ValueError("tools_config_must_be_object")
        unknown_top = set(data) - _TOP_FIELDS
        if unknown_top:
            raise ValueError(f"unknown_config_keys:{sorted(unknown_top)}")
        if "schema" in data and data["schema"] != "tools-config/1":
            raise ValueError(f"unsupported_tools_config_schema:{data['schema']}")
        base = cls()
        tools_raw = data.get("tools", {})
        if not isinstance(tools_raw, dict):
            raise ValueError("tools_must_be_object")
        unknown_tools = set(tools_raw) - set(_TOOL_NAMES)
        if unknown_tools:
            raise ValueError(f"unknown_tools:{sorted(unknown_tools)}")
        gates_raw = data.get("gates", {})
        if not isinstance(gates_raw, dict):
            raise ValueError("gates_must_be_object")
        unknown_gates = set(gates_raw) - set(_GATE_NAMES)
        if unknown_gates:
            raise ValueError(f"unknown_gates:{sorted(unknown_gates)}")
        scheme_raw = data.get("cascade_scheme", base.cascade_scheme.value)
        scheme = CascadeScheme(str(scheme_raw))
        updates: dict[str, Any] = {
            "cascade_scheme": scheme,
            "agent_grant": parse_bool(data.get("agent_grant", base.agent_grant)),
            "preferred_agent": str(data.get("preferred_agent", base.preferred_agent)),
            "preferred_gpu_engine": str(data.get("preferred_gpu_engine", base.preferred_gpu_engine)),
            "pdf_ocr_enabled": parse_bool(gates_raw.get("pdf_ocr_enabled", base.pdf_ocr_enabled)),
            "physical_deletion_enabled": parse_bool(
                gates_raw.get("physical_deletion_enabled", base.physical_deletion_enabled)
            ),
            "synthesis": SynthesisConfig.from_dict(data["synthesis"]) if "synthesis" in data else base.synthesis,
        }
        for name in _TOOL_NAMES:
            if name in tools_raw:
                updates[name] = _parse_switch(tools_raw[name], getattr(base, name))
        return cls(**updates)

    @classmethod
    def from_file(cls, path: Path) -> "ToolsConfig":
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"invalid_tools_config_path:{path}")
        payload = json.loads(path.read_text(encoding="utf-8"))
        return cls.from_dict(payload)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "ToolsConfig":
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
            agent_grant=opt_bool("FS_AGENT_GRANT", cfg.agent_grant),
            preferred_agent=preferred_agent,
            preferred_gpu_engine=preferred_gpu,
            synthesis=synthesis,
        )

    def build_registry(
        self,
        *,
        gpu_available: bool = False,
        gpu_runner=None,
        critic_scorer=None,
    ) -> EngineRegistry:
        registry = EngineRegistry()
        registry.register(TesseractEngine(enabled=self.tesseract.enabled))
        registry.register(PaddleEngine(enabled=self.paddle.enabled))
        if critic_scorer is not None or self.multitask_critic_v2.enabled:
            registry.register(
                MultiTaskCriticV2Engine(scorer=critic_scorer, enabled=self.multitask_critic_v2.enabled)
            )
        registry.register(
            VlmGpuEngine(
                runner=gpu_runner,
                gpu_available=gpu_available and self.vlm_gpu.enabled,
                endpoint=self.vlm_gpu.endpoint if self.vlm_gpu.enabled else None,
                engine_id="vlm_gpu",
                model=self.vlm_gpu.model or "Qwen/Qwen3-VL-8B-Instruct",
                role="l3b_arbiter",
                timeout_s=self.vlm_gpu.timeout_s,
                enabled=self.vlm_gpu.enabled,
            )
        )
        registry.register(
            VlmGpuEngine(
                gpu_available=gpu_available and self.paddleocr_vl.enabled,
                endpoint=self.paddleocr_vl.endpoint if self.paddleocr_vl.enabled else None,
                engine_id="paddleocr_vl",
                model=self.paddleocr_vl.model or "PaddlePaddle/PaddleOCR-VL-1.8",
                role="l3a_structural",
                timeout_s=self.paddleocr_vl.timeout_s,
                enabled=self.paddleocr_vl.enabled,
            )
        )
        registry.register(
            DeepSeekGpuEngine(
                runner=gpu_runner,
                gpu_available=gpu_available and self.deepseek_ocr_2.enabled,
                endpoint=self.deepseek_ocr_2.endpoint if self.deepseek_ocr_2.enabled else None,
                timeout_s=self.deepseek_ocr_2.timeout_s,
                enabled=self.deepseek_ocr_2.enabled,
            )
        )
        return registry

    def build_cascade_policy(
        self,
        *,
        gpu_available: bool = False,
        threshold: float = 0.85,
        evidence_dpi: int | None = None,
    ) -> CascadePolicy:
        agent_enabled = False
        if self.preferred_agent in ("agy", "codex") and not self.synthesis.is_disabled(self.preferred_agent):
            agent_enabled = getattr(self, self.preferred_agent).enabled
        gpu_enabled = False
        if self.preferred_gpu_engine in ("vlm_gpu", "paddleocr_vl", "deepseek_ocr_2") and not self.synthesis.is_disabled(
            self.preferred_gpu_engine
        ):
            gpu_enabled = getattr(self, self.preferred_gpu_engine).enabled
        return CascadePolicy(
            scheme=self.cascade_scheme,
            threshold=threshold,
            gpu_available=gpu_available and gpu_enabled,
            agent_grant=self.agent_grant and agent_enabled,
            preferred_gpu_engine=self.preferred_gpu_engine,
            preferred_agent=self.preferred_agent,
            evidence_dpi=self.synthesis.evidence_dpi if evidence_dpi is None else evidence_dpi,
            max_escalations_per_page=self.synthesis.max_escalations_per_page,
            budget_usd8=self.synthesis.budget_usd8,
        )

    def build_cli_adapters(self) -> dict[str, AgyDirectAdapter | CodexDirectAdapter]:
        return {
            "agy": AgyDirectAdapter(
                DirectCliConfig(
                    agy_enabled=self.agy.enabled,
                    model=self.agy.model,
                    timeout_s=self.agy.timeout_s,
                    max_calls_per_run=self.agy.max_calls_per_run,
                    memory_limit_mb=0 if self.agy.auth_home else 512,
                    auth_home=self.agy.auth_home,
                )
            ),
            "codex": CodexDirectAdapter(
                DirectCliConfig(
                    codex_enabled=self.codex.enabled,
                    model=self.codex.model,
                    timeout_s=self.codex.timeout_s,
                    max_calls_per_run=self.codex.max_calls_per_run,
                    memory_limit_mb=0 if self.codex.auth_home else 512,
                    auth_home=self.codex.auth_home,
                )
            ),
        }

    def build_transport_policy(
        self,
        tool_name: str,
        *,
        allow_loopback_for_tests: bool = False,
        cafile: str | None = None,
    ) -> TransportPolicy:
        if tool_name not in ("openai_responses", "anthropic", "compatible_vllm"):
            raise ValueError(f"unsupported_https_tool:{tool_name}")
        sw = getattr(self, tool_name)
        return TransportPolicy(
            enabled=sw.enabled,
            allowed_hosts=sw.allowed_hosts,
            timeout_s=sw.timeout_s,
            max_retries=0,
            require_zdr=True,
            cafile=cafile,
            allow_loopback_for_tests=allow_loopback_for_tests,
        )
