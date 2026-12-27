"""DriverRegistry mapping driver_id -> AgentDriver (pluggable for future CLI/VLM agents)."""

from __future__ import annotations

from adapters.providers.drivers.agy import AgyDriver
from adapters.providers.drivers.base import AgentDriver
from adapters.providers.drivers.codex import CodexDriver
from adapters.providers.drivers.http_vlm import HttpVlmDriver
from adapters.providers.drivers.local_gpu import LocalGpuVlmDriver


class DriverRegistry:
    """Explicit registry of AgentDriver implementations; rejects silent overwrites."""

    def __init__(self) -> None:
        self._drivers: dict[str, AgentDriver] = {}

    def register_driver(self, driver: AgentDriver, *, replace: bool = False) -> None:
        did = driver.driver_id
        if not did:
            raise ValueError("empty_driver_id")
        if driver.max_retries != 0:
            raise ValueError(f"driver_max_retries_must_be_zero:{did}")
        if did in self._drivers and not replace:
            raise ValueError(f"duplicate_driver_id:{did}")
        self._drivers[did] = driver

    def get(self, driver_id: str) -> AgentDriver:
        if driver_id not in self._drivers:
            raise KeyError(f"unregistered_driver:{driver_id}")
        return self._drivers[driver_id]

    def list_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._drivers))

    def all(self) -> tuple[AgentDriver, ...]:
        return tuple(self._drivers[k] for k in sorted(self._drivers))


def default_driver_registry() -> DriverRegistry:
    reg = DriverRegistry()
    reg.register_driver(AgyDriver())
    reg.register_driver(CodexDriver())
    reg.register_driver(LocalGpuVlmDriver())
    reg.register_driver(HttpVlmDriver("openai_responses"))
    reg.register_driver(HttpVlmDriver("anthropic"))
    reg.register_driver(HttpVlmDriver("compatible_vllm"))
    reg.register_driver(HttpVlmDriver("gemini"))
    return reg
