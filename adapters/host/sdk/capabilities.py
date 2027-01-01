"""Contract checks for the optional document-free discovery operation."""

from __future__ import annotations

import hashlib
import json
from typing import Any

import jsonschema

from .errors import SchemaError, raise_for_wire_error
from .schemas import _ROOT, ValidatedReply, parse_error_details, validate_profile_reply

_CONTRACT = (_ROOT / "schemas/host/v1/host-capabilities.json").read_bytes()
CAPABILITIES_SHA = hashlib.sha256(_CONTRACT).hexdigest()
_VALIDATOR = jsonschema.Draft202012Validator(json.loads(_CONTRACT))


def validate_capabilities(reply: Any, *, detailed: bool = False) -> dict[str, Any]:
    """Accept only a correlated response. Failure never implies a default set of formats."""
    if not isinstance(reply, dict) or reply.get("id") != "capabilities":
        raise SchemaError("capabilities_correlation_mismatch", code="BadSchema")
    if reply.get("status") == "error":
        try:
            validate_profile_reply(reply, reading=False, detailed=detailed)
        except jsonschema.ValidationError as exc:
            raise SchemaError("invalid_capabilities_failure", code="BadSchema") from exc
        raise_for_wire_error(reply["error"], retry=reply["retry"], details=parse_error_details(reply))
    if reply.get("status") != "ok" or not _VALIDATOR.is_valid(reply):
        raise SchemaError("invalid_capabilities_reply", code="BadSchema")
    return ValidatedReply(reply, schema_kind="capabilities")
