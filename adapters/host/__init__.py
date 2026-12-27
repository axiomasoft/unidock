"""Extensible host-agnostic D18 client SDK (lazy exports avoid eager jsonschema imports)."""

from __future__ import annotations

import importlib
from typing import Any

_SDK_EXPORTS = frozenset(
    {
        "AllowAllPolicyHook",
        "AllowlistPolicyHook",
        "AuthorityUnavailableError",
        "CollectingResultConsumer",
        "DockerClientTransport",
        "HostClient",
        "HostClientError",
        "HostTransport",
        "IngestManifestBuilder",
        "PolicyDeniedError",
        "PolicyHook",
        "ReceiptConflictError",
        "ResultConsumer",
        "SchemaError",
        "SourceDeniedError",
        "TransportLostError",
        "UnidockBinaryTransport",
        "UnixSocketTransport",
        "validate_address",
        "validate_feedback",
        "validate_manifest",
    }
)

__all__ = sorted(_SDK_EXPORTS)


def __getattr__(name: str) -> Any:
    if name in _SDK_EXPORTS:
        sdk = importlib.import_module("adapters.host.sdk")
        val = getattr(sdk, name)
        globals()[name] = val
        return val
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | _SDK_EXPORTS)
