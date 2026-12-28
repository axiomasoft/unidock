"""Root-pinned JSON Schema loader, cached validators, and dynamic projections (zero inline schemas)."""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Mapping, Sequence
from functools import lru_cache
from pathlib import Path
from typing import Any

import jsonschema

_SCHEMAS_ROOT = (Path(__file__).resolve().parents[2] / "schemas").resolve()


def _resolve_schema_path(relpath: str) -> Path:
    if not relpath or relpath.startswith("/") or "\\" in relpath or "\x00" in relpath:
        raise ValueError(f"unsafe_schema_relpath:{relpath}")
    parts = relpath.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"unsafe_schema_relpath:{relpath}")
    target = _SCHEMAS_ROOT / relpath
    if target.is_symlink() or not target.is_file():
        raise ValueError(f"missing_schema:{relpath}")
    resolved = target.resolve()
    if not resolved.is_relative_to(_SCHEMAS_ROOT):
        raise ValueError(f"schema_escape:{relpath}")
    return resolved


@lru_cache(maxsize=64)
def _load_schema_cached(relpath: str) -> tuple[dict[str, Any], str]:
    path = _resolve_schema_path(relpath)
    raw = path.read_bytes()
    doc = json.loads(raw.decode("utf-8"))
    if not isinstance(doc, dict):
        raise ValueError(f"schema_not_object:{relpath}")
    return doc, hashlib.sha256(raw).hexdigest()


def load_schema(relpath: str) -> tuple[dict[str, Any], str]:
    """Load a shipped JSON Schema strictly under schemas/ and return (doc_copy, sha256)."""
    doc, digest = _load_schema_cached(relpath)
    return copy.deepcopy(doc), digest


@lru_cache(maxsize=128)
def _compiled_validator(canonical_schema_json: str) -> jsonschema.Draft202012Validator:
    return jsonschema.Draft202012Validator(json.loads(canonical_schema_json))


def project_targets_schema(targets: Sequence[str]) -> dict[str, Any]:
    """Expand schemas/providers/v1/cell-transcribe.json for one or more target keys."""
    names = list(targets)
    if not names:
        raise ValueError("empty_targets")
    base, _ = load_schema("providers/v1/cell-transcribe.json")
    template_prop = copy.deepcopy(base["properties"]["value"])
    projected = copy.deepcopy(base)
    projected.pop("$id", None)
    projected["required"] = names
    projected["properties"] = {name: copy.deepcopy(template_prop) for name in names}
    return projected


def project_observation_first_slot_schema(slot_ids: Sequence[str]) -> dict[str, Any]:
    """Constrain schemas/ocr/v1/vlm-slot.json slot_id to the assigned SoM IDs."""
    ids = list(slot_ids)
    if not ids:
        raise ValueError("empty_slot_ids")
    doc, _ = load_schema("ocr/v1/vlm-slot.json")
    projected = copy.deepcopy(doc)
    projected.pop("$id", None)
    slot_prop = projected["properties"]["slot_id"]
    slot_prop.pop("pattern", None)
    slot_prop["enum"] = ids
    return projected


def project_observation_first_schema(slot_ids: Sequence[str]) -> dict[str, Any]:
    """Constrain schemas/ocr/v1/vlm-slot-batch.json to an exact bijection of slot_ids."""
    ids = list(slot_ids)
    if not ids:
        raise ValueError("empty_slot_ids")
    batch, _ = load_schema("ocr/v1/vlm-slot-batch.json")
    projected = copy.deepcopy(batch)
    projected.pop("$id", None)
    slots_schema = projected["properties"]["slots"]
    slots_schema["minItems"] = len(ids)
    slots_schema["maxItems"] = len(ids)
    slots_schema["items"] = project_observation_first_slot_schema(ids)
    return projected


def _make_nullable(node: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(node)
    if "enum" in out and None not in out["enum"]:
        out["enum"] = [*out["enum"], None]
    t = out.get("type")
    if isinstance(t, str) and t != "null":
        out["type"] = [t, "null"]
    elif isinstance(t, list) and "null" not in t:
        out["type"] = [*t, "null"]
    return out


def _strictify_node(node: Any) -> Any:
    if not isinstance(node, dict):
        return node
    out = copy.deepcopy(node)
    out.pop("$schema", None)
    out.pop("$id", None)
    if out.get("type") == "object" and isinstance(out.get("properties"), dict):
        orig_req = set(out.get("required") or ())
        new_props: dict[str, Any] = {}
        for k, v in out["properties"].items():
            child = _strictify_node(v)
            if k not in orig_req and isinstance(child, dict):
                child = _make_nullable(child)
            new_props[k] = child
        out["properties"] = new_props
        out["required"] = list(new_props.keys())
        out["additionalProperties"] = False
    elif out.get("type") == "array" and isinstance(out.get("items"), dict):
        out["items"] = _strictify_node(out["items"])
    return out


def project_strict_openai_schema(schema_doc: Mapping[str, Any]) -> dict[str, Any]:
    """Project a canonical JSON Schema to OpenAI/Codex strict mode (all properties required + nullable)."""
    projected = _strictify_node(dict(schema_doc))
    projected.pop("$schema", None)
    projected.pop("$id", None)
    return projected


def strip_null_optionals(data: Any, canonical_schema: Mapping[str, Any]) -> Any:
    """Remove keys that are optional in canonical_schema and returned as null by strict mode."""
    if isinstance(data, dict) and isinstance(canonical_schema.get("properties"), dict):
        req = set(canonical_schema.get("required") or ())
        props = canonical_schema["properties"]
        cleaned: dict[str, Any] = {}
        for k, v in data.items():
            sub_schema = props.get(k)
            if v is None and k not in req:
                continue
            if isinstance(sub_schema, dict):
                cleaned[k] = strip_null_optionals(v, sub_schema)
            else:
                cleaned[k] = v
        return cleaned
    if isinstance(data, list) and isinstance(canonical_schema.get("items"), dict):
        return [strip_null_optionals(item, canonical_schema["items"]) for item in data]
    return data


def validate_against_schema(data: Any, schema_doc: Mapping[str, Any]) -> None:
    """Fail-closed Draft 2020-12 JSON Schema validation using cached compiled validators."""
    canonical = json.dumps(dict(schema_doc), sort_keys=True, separators=(",", ":"))
    errors = list(_compiled_validator(canonical).iter_errors(data))
    if errors:
        raise ValueError(f"cli_json_schema_mismatch:{errors[0].message}")
