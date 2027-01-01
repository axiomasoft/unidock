"""Overridable host-agnostic client SDK for connecting any host app to unidock over D18."""

from .client import HostClient
from .consumers import CollectingResultConsumer, ResultConsumer
from .docker import DockerClientTransport, HostTransport
from .errors import (
    AuthorityUnavailableError,
    ErrorDetails,
    HostClientError,
    PolicyDeniedError,
    ReceiptConflictError,
    SchemaError,
    SourceDeniedError,
    TransportLostError,
    raise_for_wire_error,
)
from .manifest import IngestManifestBuilder
from .policy import AllowAllPolicyHook, AllowlistPolicyHook, PolicyHook
from .schemas import validate_address, validate_feedback, validate_manifest
from .unix_transport import UnidockBinaryTransport, UnixSocketTransport

__all__ = [
    "AllowAllPolicyHook",
    "AllowlistPolicyHook",
    "AuthorityUnavailableError",
    "CollectingResultConsumer",
    "DockerClientTransport",
    "ErrorDetails",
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
    "raise_for_wire_error",
    "validate_address",
    "validate_feedback",
    "validate_manifest",
]
