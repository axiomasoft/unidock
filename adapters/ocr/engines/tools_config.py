"""Unified fail-closed per-tool enable/disable configuration (no secrets stored)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from adapters.ocr.contracts.cascade import CascadePolicy, CascadeScheme
from adapters.ocr.engines.registry import (
    DeepSeekGpuEngine,
    EngineRegistry,
    EslavLineRecognizer,
    MultiTaskCriticV2Engine,
    PaddleEngine,
    TesseractEngine,
    VlmGpuEngine,
    is_forbidden_thinking_model,
)
from adapters.ocr.engines.synthesis_config import SynthesisConfig
from adapters.ocr.engines.tools_config_env import load_tools_config_from_env, parse_bool
from adapters.providers.config import (
    AgentConfigBundle,
    parse_agent_bundle,
    synthesize_profiles_from_tools,
)
from adapters.providers.facade import AgentFacade
from adapters.providers.transports.transport import TransportPolicy

DEFAULT_ENGINE_SWITCHES: dict[str, ToolSwitch] = {}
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
        "agents",
        "task_routes",
        "benchmark_matrix",
    }
)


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
    config_schema: str = "tools-config/1"
    agent_bundle: AgentConfigBundle | None = None

    def __post_init__(self) -> None:
        for sw_name in ("vlm_gpu", "paddleocr_vl"):
            model = getattr(self, sw_name).model
            if model and is_forbidden_thinking_model(model):
                raise ValueError(f"thinking_model_forbidden:{sw_name}:{model}")
        for blocked in self.synthesis.disabled_tools:
            if blocked in _TOOL_NAMES and getattr(self, blocked).enabled:
                raise ValueError(f"tool_hard_disabled:{blocked}")
        if self.agent_bundle is None:
            tools_map = {name: getattr(self, name).to_dict() for name in _TOOL_NAMES}
            synth = synthesize_profiles_from_tools(
                tools_map,
                preferred_agent=self.preferred_agent,
                agent_grant=self.agent_grant,
                disabled_tools=frozenset(self.synthesis.disabled_tools),
            )
            object.__setattr__(self, "agent_bundle", synth)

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
        base = {
            "schema": self.config_schema,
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
        if self.config_schema == "tools-config/2" and self.agent_bundle is not None:
            base.update(self.agent_bundle.to_dict())
        return base

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ToolsConfig:
        if not isinstance(data, Mapping):
            raise ValueError("tools_config_must_be_object")
        unknown_top = set(data) - _TOP_FIELDS
        if unknown_top:
            raise ValueError(f"unknown_config_keys:{sorted(unknown_top)}")
        schema_ver = str(data.get("schema", "tools-config/1"))
        if schema_ver not in ("tools-config/1", "tools-config/2"):
            raise ValueError(f"unsupported_tools_config_schema:{schema_ver}")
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
        synthesis = SynthesisConfig.from_dict(data["synthesis"]) if "synthesis" in data else base.synthesis
        agent_grant = parse_bool(data.get("agent_grant", base.agent_grant))
        preferred_agent = str(data.get("preferred_agent", base.preferred_agent))
        updates: dict[str, Any] = {
            "cascade_scheme": scheme,
            "agent_grant": agent_grant,
            "preferred_agent": preferred_agent,
            "preferred_gpu_engine": str(data.get("preferred_gpu_engine", base.preferred_gpu_engine)),
            "pdf_ocr_enabled": parse_bool(gates_raw.get("pdf_ocr_enabled", base.pdf_ocr_enabled)),
            "physical_deletion_enabled": parse_bool(
                gates_raw.get("physical_deletion_enabled", base.physical_deletion_enabled)
            ),
            "synthesis": synthesis,
            "config_schema": schema_ver,
        }
        for name in _TOOL_NAMES:
            if name in tools_raw:
                updates[name] = _parse_switch(tools_raw[name], getattr(base, name))
        tools_fallback = {
            name: (updates[name].to_dict() if name in updates else getattr(base, name).to_dict())
            for name in _TOOL_NAMES
        }
        if schema_ver == "tools-config/2" or "agents" in data:
            updates["agent_bundle"] = parse_agent_bundle(
                data,
                tools_fallback=tools_fallback,
                preferred_agent=preferred_agent,
                agent_grant=agent_grant,
                disabled_tools=frozenset(synthesis.disabled_tools),
            )
        return cls(**updates)

    @classmethod
    def from_file(cls, path: Path) -> ToolsConfig:
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"invalid_tools_config_path:{path}")
        payload = json.loads(path.read_text(encoding="utf-8"))
        return cls.from_dict(payload)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> ToolsConfig:
        return load_tools_config_from_env(cls, environ)

    def build_registry(
        self,
        *,
        gpu_available: bool = False,
        gpu_runner=None,
        critic_scorer=None,
        critic_model=None,
        paddle_runner=None,
        eslav_enabled: bool = False,
        model_bundle=None,
    ) -> EngineRegistry:
        registry = EngineRegistry()
        registry.register(TesseractEngine(enabled=self.tesseract.enabled))
        registry.register(PaddleEngine(runner=paddle_runner, enabled=self.paddle.enabled))
        registry.register(EslavLineRecognizer(enabled=eslav_enabled))
        eff_critic_model = critic_model
        if eff_critic_model is None and model_bundle is not None:
            eff_critic_model = getattr(model_bundle, "critic_v2", None)
        if critic_scorer is not None or eff_critic_model is not None or self.multitask_critic_v2.enabled:
            registry.register(
                MultiTaskCriticV2Engine(
                    scorer=critic_scorer,
                    model=eff_critic_model,
                    enabled=(eff_critic_model is not None or self.multitask_critic_v2.enabled),
                )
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
        effective_agent = (
            self.agent_bundle.preferred_agent
            if (self.agent_bundle is not None and self.agent_bundle.preferred_agent)
            else self.preferred_agent
        )
        agent_enabled = False
        if self.agent_bundle is not None and effective_agent in self.agent_bundle.profiles:
            prof = self.agent_bundle.profiles[effective_agent]
            agent_enabled = (
                prof.enabled
                and not self.synthesis.is_disabled(prof.profile_id)
                and not self.synthesis.is_disabled(prof.driver)
            )
        elif effective_agent in ("agy", "codex") and not self.synthesis.is_disabled(effective_agent):
            agent_enabled = getattr(self, effective_agent).enabled

        gpu_enabled = False
        if self.agent_bundle is not None and self.preferred_gpu_engine in self.agent_bundle.profiles:
            gprof = self.agent_bundle.profiles[self.preferred_gpu_engine]
            gpu_enabled = (
                gprof.enabled
                and not self.synthesis.is_disabled(gprof.profile_id)
                and not self.synthesis.is_disabled(gprof.driver)
            )
        elif self.preferred_gpu_engine in (
            "vlm_gpu",
            "paddleocr_vl",
            "deepseek_ocr_2",
        ) and not self.synthesis.is_disabled(self.preferred_gpu_engine):
            gpu_enabled = getattr(self, self.preferred_gpu_engine).enabled

        return CascadePolicy(
            scheme=self.cascade_scheme,
            threshold=threshold,
            gpu_available=gpu_available and gpu_enabled,
            agent_grant=self.agent_grant and agent_enabled,
            preferred_gpu_engine=self.preferred_gpu_engine,
            preferred_agent=effective_agent,
            evidence_dpi=self.synthesis.evidence_dpi if evidence_dpi is None else evidence_dpi,
            max_escalations_per_page=self.synthesis.max_escalations_per_page,
            budget_usd8=self.synthesis.budget_usd8,
        )

    def build_agent_facade(
        self,
        *,
        identity_monitor: Any = None,
        wallet: Any = None,
        pdf_rasterizer: Any = None,
    ) -> AgentFacade:
        if self.agent_bundle is None:
            raise ValueError("agent_bundle_unconfigured")
        return AgentFacade(
            self.agent_bundle,
            identity_monitor=identity_monitor,
            wallet=wallet,
            pdf_rasterizer=pdf_rasterizer,
        )

    @property
    def engines(self) -> dict[str, ToolSwitch]:
        """Open dict view over all configured tool/engine switches."""
        return {name: getattr(self, name) for name in _TOOL_NAMES}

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
