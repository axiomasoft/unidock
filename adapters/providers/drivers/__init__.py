"""Unified pluggable driver layer for CLI, loopback GPU, and HTTPS VLM agents."""

from adapters.providers.drivers.agy import AgyDriver
from adapters.providers.drivers.base import AgentDriver, CliDriverBase
from adapters.providers.drivers.codex import CodexDriver
from adapters.providers.drivers.http_vlm import HttpVlmDriver
from adapters.providers.drivers.local_gpu import LocalGpuVlmDriver
from adapters.providers.drivers.registry import DriverRegistry, default_driver_registry

__all__ = [
    "AgentDriver",
    "AgyDriver",
    "CliDriverBase",
    "CodexDriver",
    "DriverRegistry",
    "HttpVlmDriver",
    "LocalGpuVlmDriver",
    "default_driver_registry",
]
