"""Typed error hierarchy for D18 host client operations."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ErrorDetails:
    """Machine-readable guidance from an explicitly negotiated reply."""

    error_class: str
    stage: str
    owner: str
    retryable: bool
    reason: str


class HostClientError(Exception):
    """Base typed error for D18 host client operations."""

    def __init__(
        self, message: str, *, code: str | None = None, retry: str = "none", details: ErrorDetails | None = None
    ):
        super().__init__(message)
        self.code = code or message
        self.retry = retry
        self.details = details


class PolicyDeniedError(HostClientError):
    """Raised when a host PolicyHook narrows or rejects an action."""


class SchemaError(HostClientError):
    """Raised when a manifest, feedback payload, address, or wire reply violates its schema."""


class ReceiptConflictError(HostClientError):
    """Raised when a delivery_key is reused with conflicting bytes, SHA, or metadata."""


class SourceDeniedError(HostClientError):
    """Raised when unidock denies access to a document, path, or revoked revision."""


class AuthorityUnavailableError(HostClientError):
    """Raised when policy authority or the unidock service is unavailable or lagging."""


class TransportLostError(HostClientError):
    """Raised when the transport response is lost and status recovery is required."""


_ERROR_MAP: dict[str, type[HostClientError]] = {
    "BadSchema": SchemaError,
    "Denied": SourceDeniedError,
    "Conflict": ReceiptConflictError,
    "CursorConflict": ReceiptConflictError,
    "Unavailable": AuthorityUnavailableError,
    "offline": AuthorityUnavailableError,
}


def raise_for_wire_error(
    code: str, *, retry: str = "none", detail: str | None = None, details: ErrorDetails | None = None
) -> None:
    cls = _ERROR_MAP.get(code, HostClientError)
    raise cls(detail or code, code=code, retry=retry, details=details)
