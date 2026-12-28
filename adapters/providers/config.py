"""Multi-profile tools-config/2 parser with tools-config/1 compat and env overrides."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from adapters.providers.models import (
    AgentKind,
    AgentProfile,
    CostTier,
    InputLimits,
    PrivacyTier,
)
from adapters.providers.schemas import load_schema, validate_against_schema

_DEFAULT_CAPS = ("cell_transcribe", "observation_first", "semantic_arbiter")
_V1_AGENT_META: dict[str, tuple[str, str, str, str, str, int, tuple[str, ...]]] = {
    "vlm_gpu": (
        "local_vlm_gpu",
        AgentKind.LOCAL_GPU.value,
        "qwen3-vl",
        PrivacyTier.LOCAL_OFFLINE.value,
        CostTier.FREE_LOCAL.value,
        10,
        _DEFAULT_CAPS,
    ),
    "paddleocr_vl": (
        "local_vlm_gpu",
        AgentKind.LOCAL_GPU.value,
        "paddleocr-vl",
        PrivacyTier.LOCAL_OFFLINE.value,
        CostTier.FREE_LOCAL.value,
        15,
        ("cell_transcribe", "observation_first"),
    ),
    "deepseek_ocr_2": (
        "local_vlm_gpu",
        AgentKind.LOCAL_GPU.value,
        "deepseek",
        PrivacyTier.LOCAL_OFFLINE.value,
        CostTier.FREE_LOCAL.value,
        20,
        ("cell_transcribe",),
    ),
    "agy": (
        "agy",
        AgentKind.CLI.value,
        "gemini",
        PrivacyTier.CLI_SANDBOX.value,
        CostTier.MEDIUM.value,
        30,
        (*_DEFAULT_CAPS, "visual_page_extract"),
    ),
    "codex": (
        "codex",
        AgentKind.CLI.value,
        "openai",
        PrivacyTier.CLI_SANDBOX.value,
        CostTier.HIGH.value,
        35,
        (*_DEFAULT_CAPS, "visual_page_extract"),
    ),
    "openai_responses": (
        "openai_responses",
        AgentKind.HTTP.value,
        "openai",
        PrivacyTier.EXTERNAL_HTTPS.value,
        CostTier.HIGH.value,
        60,
        (*_DEFAULT_CAPS, "visual_page_extract"),
    ),
    "anthropic": (
        "anthropic",
        AgentKind.HTTP.value,
        "anthropic",
        PrivacyTier.EXTERNAL_HTTPS.value,
        CostTier.HIGH.value,
        65,
        (*_DEFAULT_CAPS, "visual_page_extract"),
    ),
    "compatible_vllm": (
        "compatible_vllm",
        AgentKind.HTTP.value,
        "vllm",
        PrivacyTier.EXTERNAL_HTTPS.value,
        CostTier.MEDIUM.value,
        50,
        _DEFAULT_CAPS,
    ),
}


def _infer_family(model: str, fallback: str) -> str:
    low = (model or "").lower()
    for token, fam in (
        ("gemini", "gemini"),
        ("gpt-", "openai"),
        ("claude", "anthropic"),
        ("qwen3-vl", "qwen3-vl"),
        ("qwen", "qwen"),
        ("paddleocr-vl", "paddleocr-vl"),
        ("deepseek", "deepseek"),
    ):
        if token in low:
            return fam
    return fallback


def _parse_bool(raw: str) -> bool:
    norm = raw.strip().lower()
    if norm in ("1", "true", "yes", "on"):
        return True
    if norm in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"invalid_bool:{raw}")


@dataclass(frozen=True)
class TaskRouteSpec:
    candidates: tuple[str, ...]
    max_privacy_tier: str | None = None
    max_cost_tier: str | None = None


@dataclass(frozen=True)
class BenchmarkCombination:
    combo_id: str
    local_ocr: str
    agent_profile: str
    task_id: str

    def to_dict(self) -> dict[str, str]:
        return {
            "id": self.combo_id,
            "local_ocr": self.local_ocr,
            "agent_profile": self.agent_profile,
            "task_id": self.task_id,
        }


@dataclass(frozen=True)
class AgentConfigBundle:
    profiles: dict[str, AgentProfile]
    task_routes: dict[str, TaskRouteSpec]
    benchmark_matrix: tuple[BenchmarkCombination, ...]
    preferred_agent: str
    agent_grant: bool
    disabled_tools: frozenset[str] = frozenset()

    def get_profile(self, profile_id: str) -> AgentProfile:
        if profile_id not in self.profiles:
            raise KeyError(f"unknown_agent_profile:{profile_id}")
        return self.profiles[profile_id]

    def to_dict(self) -> dict[str, Any]:
        return {
            "agents": {
                pid: {
                    "driver": p.driver,
                    "kind": p.kind,
                    "enabled": p.enabled,
                    "model": p.model,
                    "model_family": p.model_family,
                    "effort": p.effort,
                    "capabilities": list(p.capabilities),
                    "input_limits": {
                        "max_image_bytes": p.input_limits.max_image_bytes,
                        "max_image_pixels": p.input_limits.max_image_pixels,
                        "max_dpi": p.input_limits.max_dpi,
                        "supports_direct_pdf": p.input_limits.supports_direct_pdf,
                        "supports_multi_image": p.input_limits.supports_multi_image,
                        "max_output_bytes": p.input_limits.max_output_bytes,
                    },
                    "privacy_tier": p.privacy_tier,
                    "priority": p.priority,
                    "cost_tier": p.cost_tier,
                    "timeout_s": p.timeout_s,
                    "max_calls_per_run": p.max_calls_per_run,
                    "memory_limit_mb": p.memory_limit_mb,
                    "auth_home": p.auth_home,
                    "endpoint": p.endpoint,
                    "allowed_hosts": list(p.allowed_hosts),
                    "api_key_env": p.api_key_env,
                    "binary_path": p.binary_path,
                    "extra_args": list(p.extra_args),
                    "verify_model_identity": p.verify_model_identity,
                    "require_reported_model": p.require_reported_model,
                }
                for pid, p in sorted(self.profiles.items())
            },
            "task_routes": {
                tid: {
                    "candidates": list(r.candidates),
                    "max_privacy_tier": r.max_privacy_tier,
                    "max_cost_tier": r.max_cost_tier,
                }
                for tid, r in sorted(self.task_routes.items())
            },
            "benchmark_matrix": {"combinations": [c.to_dict() for c in self.benchmark_matrix]},
        }


def _parse_limits(raw: Mapping[str, Any] | None) -> InputLimits:
    if not raw:
        return InputLimits()
    base = InputLimits()
    return InputLimits(
        max_image_bytes=int(raw.get("max_image_bytes", base.max_image_bytes)),
        max_image_pixels=int(raw.get("max_image_pixels", base.max_image_pixels)),
        max_dpi=int(raw.get("max_dpi", base.max_dpi)),
        supports_direct_pdf=bool(raw.get("supports_direct_pdf", base.supports_direct_pdf)),
        supports_multi_image=bool(raw.get("supports_multi_image", base.supports_multi_image)),
        max_output_bytes=int(raw.get("max_output_bytes", base.max_output_bytes)),
    )


def _parse_profile(pid: str, raw: Mapping[str, Any]) -> AgentProfile:
    return AgentProfile(
        profile_id=pid,
        driver=str(raw["driver"]),
        kind=str(raw["kind"]),
        enabled=bool(raw["enabled"]),
        model=str(raw.get("model", "")),
        model_family=str(raw["model_family"]),
        effort=raw.get("effort"),
        capabilities=tuple(str(c) for c in raw.get("capabilities", ())),
        input_limits=_parse_limits(raw.get("input_limits")),
        privacy_tier=str(raw.get("privacy_tier", PrivacyTier.CLI_SANDBOX.value)),
        priority=int(raw.get("priority", 50)),
        cost_tier=str(raw.get("cost_tier", CostTier.MEDIUM.value)),
        timeout_s=float(raw.get("timeout_s", 120.0)),
        max_calls_per_run=int(raw.get("max_calls_per_run", 16)),
        memory_limit_mb=int(raw.get("memory_limit_mb", 0)),
        auth_home=raw.get("auth_home"),
        endpoint=raw.get("endpoint"),
        allowed_hosts=tuple(str(h) for h in raw.get("allowed_hosts", ())),
        api_key_env=raw.get("api_key_env"),
        binary_path=raw.get("binary_path"),
        extra_args=tuple(str(a) for a in raw.get("extra_args", ())),
        verify_model_identity=bool(raw.get("verify_model_identity", True)),
        require_reported_model=bool(raw.get("require_reported_model", False)),
    )


def synthesize_profiles_from_tools(
    tools_map: Mapping[str, Mapping[str, Any]],
    *,
    preferred_agent: str,
    agent_grant: bool,
    disabled_tools: frozenset[str] = frozenset(),
) -> AgentConfigBundle:
    """Build backward-compatible AgentConfigBundle from tools-config/1 `tools` map."""
    profiles: dict[str, AgentProfile] = {}
    for name, sw in tools_map.items():
        if name not in _V1_AGENT_META:
            continue
        driver, kind, default_fam, priv, cost, prio, caps = _V1_AGENT_META[name]
        model = str(sw.get("model", ""))
        profiles[name] = AgentProfile(
            profile_id=name,
            driver=driver,
            kind=kind,
            enabled=bool(sw.get("enabled", False)),
            model=model,
            model_family=_infer_family(model, default_fam),
            effort=None,
            capabilities=caps,
            input_limits=InputLimits(
                max_image_bytes=4 << 20 if kind == AgentKind.CLI.value else 2 << 20,
                max_image_pixels=8_000_000 if kind == AgentKind.CLI.value else 1_003_520,
                max_dpi=300 if kind == AgentKind.CLI.value else 400,
                supports_direct_pdf=False,
                supports_multi_image=True,
                max_output_bytes=1_048_576 if kind == AgentKind.CLI.value else 65_536,
            ),
            privacy_tier=priv,
            priority=prio,
            cost_tier=cost,
            timeout_s=float(sw.get("timeout_s", 120.0 if kind == AgentKind.CLI.value else 30.0)),
            max_calls_per_run=int(sw.get("max_calls_per_run", 16)),
            memory_limit_mb=0
            if (kind == AgentKind.CLI.value and sw.get("auth_home"))
            else (512 if kind == AgentKind.CLI.value else 0),
            auth_home=sw.get("auth_home"),
            endpoint=sw.get("endpoint"),
            allowed_hosts=tuple(str(h) for h in sw.get("allowed_hosts", ())),
        )
    ordered = tuple(sorted(profiles, key=lambda k: (profiles[k].priority, k)))
    task_routes = {
        tid: TaskRouteSpec(candidates=tuple(p for p in ordered if tid in profiles[p].capabilities))
        for tid in ("cell_transcribe", "observation_first", "visual_page_extract", "semantic_arbiter")
    }
    return AgentConfigBundle(
        profiles=profiles,
        task_routes=task_routes,
        benchmark_matrix=(),
        preferred_agent=preferred_agent,
        agent_grant=agent_grant,
        disabled_tools=disabled_tools,
    )


def parse_agent_bundle(
    raw: Mapping[str, Any],
    *,
    tools_fallback: Mapping[str, Mapping[str, Any]],
    preferred_agent: str,
    agent_grant: bool,
    disabled_tools: frozenset[str] = frozenset(),
) -> AgentConfigBundle:
    """Parse tools-config/2 agent sections (validated against schemas/providers/v1/tools-config.json)."""
    if raw.get("schema") == "tools-config/2":
        schema_doc, _ = load_schema("providers/v1/tools-config.json")
        validate_against_schema(dict(raw), schema_doc)
    agents_raw = raw.get("agents")
    if not isinstance(agents_raw, Mapping) or not agents_raw:
        return synthesize_profiles_from_tools(
            tools_fallback,
            preferred_agent=preferred_agent,
            agent_grant=agent_grant,
            disabled_tools=disabled_tools,
        )
    profiles = {str(pid): _parse_profile(str(pid), cfg) for pid, cfg in agents_raw.items()}
    routes: dict[str, TaskRouteSpec] = {}
    for tid, rcfg in (raw.get("task_routes") or {}).items():
        routes[str(tid)] = TaskRouteSpec(
            candidates=tuple(str(c) for c in rcfg.get("candidates", ())),
            max_privacy_tier=rcfg.get("max_privacy_tier"),
            max_cost_tier=rcfg.get("max_cost_tier"),
        )
    combos: list[BenchmarkCombination] = []
    for item in (raw.get("benchmark_matrix") or {}).get("combinations") or ():
        combos.append(
            BenchmarkCombination(
                combo_id=str(item["id"]),
                local_ocr=str(item["local_ocr"]),
                agent_profile=str(item["agent_profile"]),
                task_id=str(item["task_id"]),
            )
        )
    return AgentConfigBundle(
        profiles=profiles,
        task_routes=routes,
        benchmark_matrix=tuple(combos),
        preferred_agent=preferred_agent,
        agent_grant=agent_grant,
        disabled_tools=disabled_tools,
    )


def apply_env_overrides(bundle: AgentConfigBundle, env: Mapping[str, str]) -> AgentConfigBundle:
    """Apply FS_AGENT_PROFILE and FS_AGENT_PROFILE_<UPPER_ID>_{ENABLED,MODEL,EFFORT,AUTH_HOME}."""
    preferred = bundle.preferred_agent
    if env.get("FS_AGENT_PROFILE", "").strip():
        preferred = env["FS_AGENT_PROFILE"].strip()
    updated = dict(bundle.profiles)
    for pid, prof in bundle.profiles.items():
        key = pid.upper().replace("-", "_")
        prefix = f"FS_AGENT_PROFILE_{key}_"
        changes: dict[str, Any] = {}
        if f"{prefix}ENABLED" in env:
            changes["enabled"] = _parse_bool(env[f"{prefix}ENABLED"])
        if env.get(f"{prefix}MODEL", "").strip():
            changes["model"] = env[f"{prefix}MODEL"].strip()
        if f"{prefix}EFFORT" in env:
            raw_eff = env[f"{prefix}EFFORT"].strip()
            changes["effort"] = raw_eff or None
        if f"{prefix}AUTH_HOME" in env:
            raw_auth = env[f"{prefix}AUTH_HOME"].strip()
            changes["auth_home"] = raw_auth or None
        if changes:
            updated[pid] = replace(prof, **changes)
    return replace(bundle, profiles=updated, preferred_agent=preferred)
