"""JSON Schema validators for D18 host-ingest, host-response, host-read, address, and feedback."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import jsonschema

from adapters.wire import encode

from .content import check_summary
from .errors import ErrorDetails, SchemaError

_ROOT = Path(__file__).resolve().parents[3]
_INGEST_VALIDATOR = jsonschema.Draft202012Validator(
    json.loads((_ROOT / "schemas/host/v1/host-ingest.json").read_bytes())
)
_RESPONSE_VALIDATOR = jsonschema.Draft202012Validator(
    json.loads((_ROOT / "schemas/host/v1/host-response.json").read_bytes())
)
_READ_VALIDATOR = jsonschema.Draft202012Validator(json.loads((_ROOT / "schemas/host/v1/host-read.json").read_bytes()))
_ADDRESS_VALIDATOR = jsonschema.Draft202012Validator(json.loads((_ROOT / "schemas/v1/address.json").read_bytes()))
_FEEDBACK_VALIDATOR = jsonschema.Draft202012Validator(
    json.loads((_ROOT / "schemas/host/v1/feedback.json").read_bytes())
)


_CONTENT_SCHEMA = (_ROOT / "schemas/host/v1/content-summary.json").read_bytes()
_CONTENT_SHA = hashlib.sha256(_CONTENT_SCHEMA).hexdigest()
_CONTENT_VALIDATOR = jsonschema.Draft202012Validator(json.loads(_CONTENT_SCHEMA))

_DETAILS_SCHEMA = (_ROOT / "schemas/host/v1/error-details.json").read_bytes()
_DETAILS_SHA = hashlib.sha256(_DETAILS_SCHEMA).hexdigest()
_DETAILS_VALIDATOR = jsonschema.Draft202012Validator(json.loads(_DETAILS_SCHEMA))


def parse_error_details(reply: Mapping[str, Any]) -> ErrorDetails | None:
    raw = reply.get("error_details")
    if raw is None:
        return None
    if not _DETAILS_VALIDATOR.is_valid(raw):
        raise SchemaError("invalid_error_details", code="BadSchema")
    reason = raw["reason"]
    if reply.get("status") == "error":
        expected = "Limit" if reason in {"capacity_exhausted", "overloaded"} else reason
        retry = "lookup" if reason == "UnknownCommit" else "none"
        if reply.get("error") != expected or reply.get("retry") != retry:
            raise SchemaError("error_code_mismatch", code="BadSchema")
    else:
        data = reply.get("data")
        if not isinstance(data, dict) or data.get("state") != "failed":
            raise SchemaError("unexpected_error_details", code="BadSchema")
        if reason not in (data.get("reason"), "Unavailable") or raw["retryable"]:
            raise SchemaError("failure_reason_mismatch", code="BadSchema")
    return ErrorDetails(raw["class"], raw["stage"], raw["owner"], raw["retryable"], reason)


def validate_profile_reply(
    reply: dict[str, Any], *, reading: bool, detailed: bool, validator: Any = None, content_summary: bool = False
) -> None:
    """Check the closed extension and the unchanged base contract separately."""
    if not isinstance(reply, dict):
        raise SchemaError("expected_reply_object", code="BadSchema")
    data = reply.get("data")
    failure = reply.get("status") == "error" or (reading and isinstance(data, dict) and data.get("state") == "failed")
    if detailed and failure:
        if parse_error_details(reply) is None:
            raise SchemaError("missing_error_details", code="BadSchema")
        reply = {key: value for key, value in reply.items() if key != "error_details"}
    elif "error_details" in reply:
        raise SchemaError("unexpected_error_details", code="BadSchema")
    if validator is None:
        validator = _READ_VALIDATOR if reading else _RESPONSE_VALIDATOR
    if content_summary and reading and isinstance(data, dict) and data.get("state") in ("page", "item"):
        summary = data.get("content_summary")
        if not isinstance(summary, dict) or not _CONTENT_VALIDATOR.is_valid(summary):
            raise SchemaError("invalid_content_summary", code="BadSchema")
        base = {key: value for key, value in data.items() if key != "content_summary"}
        validator.validate({**reply, "data": base})
        check_summary(base, summary)
    elif isinstance(data, dict) and "content_summary" in data:
        raise SchemaError("unexpected_content_summary", code="BadSchema")
    else:
        validator.validate(reply)


class ValidatedReply(dict):
    """Schema-validated wire reply dict avoiding redundant multi-pass validation of large payloads."""

    __slots__ = ("schema_kind",)

    def __init__(self, data: Mapping[str, Any], *, schema_kind: str) -> None:
        super().__init__(data)
        self.schema_kind = schema_kind


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_input_bytes(path_or_bytes: bytes | bytearray | Path | str) -> bytes:
    if isinstance(path_or_bytes, (bytes, bytearray)):
        return bytes(path_or_bytes)
    path = Path(path_or_bytes)
    if path.is_symlink() or not path.is_file():
        raise SchemaError(f"input must be a regular non-symlink file: {path}", code="BadSchema")
    return path.read_bytes()


def validate_manifest(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """Validate a D18 host-ingest/1 manifest strictly against schemas/host/v1/host-ingest.json."""
    obj = json.loads(encode(dict(manifest)))
    errors = list(_INGEST_VALIDATOR.iter_errors(obj))
    if errors:
        raise SchemaError(errors[0].message, code="BadSchema")
    return obj


def validate_feedback(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Validate a feedback/amendment payload against schemas/host/v1/feedback.json."""
    obj = json.loads(encode(dict(payload)))
    errors = list(_FEEDBACK_VALIDATOR.iter_errors(obj))
    if errors:
        raise SchemaError(errors[0].message, code="BadSchema")
    return obj


def validate_address(address: Mapping[str, Any]) -> dict[str, Any]:
    """Validate an observation address against schemas/v1/address.json."""
    obj = json.loads(encode(dict(address)))
    errors = list(_ADDRESS_VALIDATOR.iter_errors(obj))
    if errors:
        raise SchemaError(errors[0].message, code="BadSchema")
    return obj
