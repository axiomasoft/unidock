"""JSON Schema validators for D18 host-ingest, host-response, host-read, address, and feedback."""

from __future__ import annotations

from collections.abc import Mapping
import hashlib
import json
from pathlib import Path
from typing import Any

import jsonschema

from adapters.wire import encode
from .errors import SchemaError

_ROOT = Path(__file__).resolve().parents[3]
_INGEST_VALIDATOR = jsonschema.Draft202012Validator(
    json.loads((_ROOT / "schemas/host/v1/host-ingest.json").read_bytes())
)
_RESPONSE_VALIDATOR = jsonschema.Draft202012Validator(
    json.loads((_ROOT / "schemas/host/v1/host-response.json").read_bytes())
)
_READ_VALIDATOR = jsonschema.Draft202012Validator(
    json.loads((_ROOT / "schemas/host/v1/host-read.json").read_bytes())
)
_ADDRESS_VALIDATOR = jsonschema.Draft202012Validator(
    json.loads((_ROOT / "schemas/v1/address.json").read_bytes())
)
_FEEDBACK_VALIDATOR = jsonschema.Draft202012Validator(
    json.loads((_ROOT / "schemas/host/v1/feedback.json").read_bytes())
)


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
