"""Prompt bundle loader combining versioned markdown prompts with model.json dictionaries."""

from __future__ import annotations

from collections.abc import Mapping
import hashlib
import json
from pathlib import Path
from typing import Any

from adapters.extensions.sanitizer import (
    SanitizationReceipt,
    SanitizerPolicy,
    UntrustedDocumentSanitizer,
)

__all__ = [
    "PROMPT_STEPS",
    "SanitizationReceipt",
    "SanitizerPolicy",
    "UntrustedDocumentSanitizer",
    "build_sanitized_escalation_prompt",
    "load_prompt_bundle",
]

_EXT_ROOT = Path(__file__).resolve().parents[1]
_PROMPTS_DIR = _EXT_ROOT / "prompts"
_DEFAULT_MODEL_PATH = _EXT_ROOT / "model.json"

PROMPT_STEPS: Mapping[str, str] = {
    "extraction:global": "global.md",
    "extraction:discovery": "discovery.md",
    "extraction:column_mapper": "column_mapper.md",
    "extraction:rows": "rows.md",
    "extraction:attached_full": "attached_full.md",
    "extraction:repair": "repair.md",
    "audit:rules": "audit_rules.md",
}
_USER_HEADING = "## Инструкция для user-сообщения"


def _split_user_instruction(content: str) -> tuple[str, str]:
    idx = content.find(_USER_HEADING)
    if idx < 0:
        return content.strip(), ""
    system_part = content[:idx].strip()
    rest = content[idx:]
    nl = rest.find("\n")
    if nl < 0:
        return system_part, ""
    tail = rest[nl + 1 :]
    next_h = tail.find("\n## ")
    user_part = (tail[:next_h] if next_h >= 0 else tail).strip()
    return system_part, user_part


def load_prompt_bundle(
    step: str,
    *,
    model_weights: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Load global + step prompt markdown and live dictionaries with deterministic SHA-256 rules_hash."""
    filename = PROMPT_STEPS.get(step)
    if filename is None:
        raise ValueError(f"unknown_prompt_step:{step}")
    step_path = _PROMPTS_DIR / filename
    if not step_path.is_file():
        raise FileNotFoundError(f"prompt_file_missing:{step_path}")

    parts: list[str] = []
    if step != "extraction:global":
        global_path = _PROMPTS_DIR / PROMPT_STEPS["extraction:global"]
        if global_path.is_file():
            parts.append(global_path.read_text(encoding="utf-8").strip())

    raw_step = step_path.read_text(encoding="utf-8").strip()
    step_system, user_part = _split_user_instruction(raw_step)
    parts.append(step_system)
    system_text = "\n\n".join(p for p in parts if p)

    weights = model_weights
    if weights is None:
        model_data = json.loads(_DEFAULT_MODEL_PATH.read_text(encoding="utf-8"))
        weights = model_data.get("weights") or {}

    dictionaries: dict[str, Any] = {
        "column_role_tokens": dict(weights.get("column_role_tokens") or {}),
        "passport_field_tokens": dict(weights.get("passport_field_tokens") or {}),
        "total_label_aliases": dict(weights.get("total_label_aliases") or {}),
        "resource_type_tokens": dict(weights.get("resource_type_tokens") or {}),
        "service_sheets": dict(weights.get("service_sheets") or {}),
    }
    hash_payload = json.dumps(
        {"step": step, "system": system_text, "user": user_part, "dictionaries": dictionaries},
        ensure_ascii=False,
        sort_keys=True,
    ).encode("utf-8")
    return {
        "step": step,
        "system": system_text,
        "user": user_part,
        "rules_hash": hashlib.sha256(hash_payload).hexdigest(),
        "dictionaries": dictionaries,
    }


def build_sanitized_escalation_prompt(
    step: str,
    document_text: str,
    *,
    sanitizer: UntrustedDocumentSanitizer | None = None,
    model_weights: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Load prompt bundle and safely fence untrusted document text for external escalation."""
    bundle = load_prompt_bundle(step, model_weights=model_weights)
    san = sanitizer or UntrustedDocumentSanitizer()
    payload = san.sanitize(document_text)
    user_parts = [p for p in (bundle["user"], payload.framed_text) if p]
    return {
        **bundle,
        "user": "\n\n".join(user_parts),
        "sanitized_text": payload.text,
        "sanitization_receipt": payload.receipt.to_dict(),
    }
