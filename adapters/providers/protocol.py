"""Pure wire codecs, Blind-First guards, and Observation-First validation. No I/O."""

from __future__ import annotations

import base64
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import re
from typing import Any

from adapters.wire import encode, require, sha, strict

SOM_ALPHABET = "ACDEFGHJKMNPQRTUVWXY"  # 20 chars: no 0-9, no B/I/L/O/S/Z homoglyphs
SOM_TAG_PATTERN = r"^[ACDEFGHJKMNPQRTUVWXY]{2}$"
FORBIDDEN_KEYS = frozenset({
    "ocr_candidates",
    "ocr_text",
    "expected_sum",
    "row_total",
    "col_total",
    "neighbor_numbers",
    "neighbors",
    "conflict_card",
    "candidates",
})
VLM_SLOT_FIELD_ORDER = (
    "slot_id",
    "visual_quality",
    "cell_state",
    "raw_lexeme",
    "uncertainty_reason",
    "decimal_check_str",
)
VISUAL_QUALITIES = ("sharp", "degraded_readable", "occluded_stamp", "clipped_edge", "unreadable")
CELL_STATES = ("value_present", "explicit_zero", "empty_blank", "dash_or_absent", "unreadable_gap")
UNCERTAINTY_REASONS = (
    "none",
    "blur_low_dpi",
    "stamp_or_signature",
    "cut_border",
    "ambiguous_separator",
    "ambiguous_sign",
    "conflicting_glyph",
)
VALID_MEDIA_RESOLUTIONS = frozenset({"low", "medium", "high", "ultra_high"})
_DECIMAL_CHECK_RE = re.compile(r"^-?[0-9]+(\.[0-9]+)?$")
_LEXEME_NUM_RE = re.compile(r"^[+-]?(?:[0-9]+|[0-9]{1,3}(?: [0-9]{3})+)(?:[.,][0-9]+)?$")
_AMBIG_SEP_RE = re.compile(r"^[+-]?[0-9]{1,3}[.,][0-9]{3}$")
_DASH_TOKENS = frozenset({"-", "–", "—", "―", "−"})


class AnchorLeakError(ValueError):
    """Raised when forbidden anchoring keys are present in an L3 wire payload."""


def som_tag(slot_idx: int) -> str:
    n = len(SOM_ALPHABET)
    require(type(slot_idx) is int and 0 <= slot_idx < n * n, "invalid_slot_idx")
    tag = SOM_ALPHABET[slot_idx // n] + SOM_ALPHABET[slot_idx % n]
    require(not any(ch.isdigit() for ch in tag), "som_tag_must_be_non_numeric")
    return tag


def assert_no_forbidden_keys(obj: Any, *, context_keys: Sequence[str] = ()) -> None:
    for key in context_keys:
        if isinstance(key, str) and key.casefold() in FORBIDDEN_KEYS:
            raise AnchorLeakError(f"forbidden_context_key:{key}")
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str) and k.casefold() in FORBIDDEN_KEYS:
                raise AnchorLeakError(f"forbidden_payload_key:{k}")
            assert_no_forbidden_keys(v)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            assert_no_forbidden_keys(item)


def schema(targets):
    return {
        "type": "object",
        "additionalProperties": False,
        "required": list(targets),
        "properties": {k: {"type": ["string", "null"]} for k in targets},
    }


def observation_first_slot_schema(slot_ids: Sequence[str]) -> dict[str, Any]:
    ids = list(slot_ids)
    require(bool(ids), "empty_slot_ids")
    return {
        "type": "object",
        "additionalProperties": False,
        "required": list(VLM_SLOT_FIELD_ORDER),
        "properties": {
            "slot_id": {"type": "string", "enum": ids},
            "visual_quality": {"type": "string", "enum": list(VISUAL_QUALITIES)},
            "cell_state": {"type": "string", "enum": list(CELL_STATES)},
            "raw_lexeme": {"type": ["string", "null"], "maxLength": 64},
            "uncertainty_reason": {"type": "string", "enum": list(UNCERTAINTY_REASONS)},
            "decimal_check_str": {"type": ["string", "null"], "pattern": r"^-?[0-9]+(\.[0-9]+)?$"},
        },
    }


def observation_first_batch_schema(slot_ids: Sequence[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["slots"],
        "properties": {
            "slots": {
                "type": "array",
                "minItems": len(slot_ids),
                "maxItems": len(slot_ids),
                "items": observation_first_slot_schema(slot_ids),
            }
        },
    }


def dynamic_output_cap(slot_count: int) -> int:
    return 15 + 65 * max(1, int(slot_count))


def core_parse_decimal(raw_lexeme: str | None) -> Decimal | None:
    """Strict Decimal parser for raw VLM lexemes; returns None on invalid or ambiguous masks."""
    if raw_lexeme is None or type(raw_lexeme) is not str:
        return None
    text = raw_lexeme.strip()
    if not text or len(text) > 64 or text in _DASH_TOKENS:
        return None
    neg_paren = False
    if text.startswith("(") and text.endswith(")") and len(text) >= 3:
        neg_paren = True
        text = text[1:-1].strip()
    norm = (
        text.replace("\u00a0", " ")
        .replace("\u2009", " ")
        .replace("\u202f", " ")
        .replace("−", "-")
        .replace("–", "-")
    )
    norm = " ".join(norm.split())
    if not _LEXEME_NUM_RE.fullmatch(norm) or _AMBIG_SEP_RE.fullmatch(norm):
        return None
    if neg_paren:
        if norm.startswith(("+", "-")):
            return None
        norm = "-" + norm
    try:
        val = Decimal(norm.replace(" ", "").replace(",", "."))
    except InvalidOperation:
        return None
    return val if val.is_finite() else None


def _gap_slot(slot_id: str, vq: str, cs: str, raw: str | None, reason: str, gap_reason: str) -> dict[str, Any]:
    return {
        "slot_id": slot_id,
        "status": "gap",
        "state_4": "gap",
        "decimal": None,
        "raw_lexeme": raw,
        "visual_quality": vq,
        "cell_state": cs,
        "uncertainty_reason": reason,
        "gap_reason": gap_reason,
    }


def validate_observation_first_slot(slot: dict[str, Any], *, allowed_slot_ids: set[str] | None = None) -> dict[str, Any]:
    require(type(slot) is dict and set(slot.keys()) == set(VLM_SLOT_FIELD_ORDER), "slot_fields_mismatch")
    slot_id = slot["slot_id"]
    vq = slot["visual_quality"]
    cs = slot["cell_state"]
    raw = slot["raw_lexeme"]
    reason = slot["uncertainty_reason"]
    chk = slot["decimal_check_str"]
    require(type(slot_id) is str and bool(re.fullmatch(SOM_TAG_PATTERN, slot_id)), "invalid_slot_id")
    if allowed_slot_ids is not None:
        require(slot_id in allowed_slot_ids, "unexpected_slot_id")
    require(vq in VISUAL_QUALITIES and cs in CELL_STATES and reason in UNCERTAINTY_REASONS, "invalid_enum")
    require(raw is None or (type(raw) is str and len(raw) <= 64), "invalid_raw_lexeme")
    require(chk is None or (type(chk) is str and bool(_DECIMAL_CHECK_RE.fullmatch(chk))), "invalid_decimal_check_str")

    if vq == "unreadable":
        if raw is not None or chk is not None or cs != "unreadable_gap":
            return _gap_slot(slot_id, vq, cs, raw, reason, "self_inconsistent_vlm")
        return _gap_slot(slot_id, vq, cs, None, reason, "unreadable_gap")
    if vq == "clipped_edge":
        return _gap_slot(slot_id, vq, cs, raw, reason, "clipped_edge")
    if cs == "unreadable_gap":
        if chk is not None:
            return _gap_slot(slot_id, vq, cs, raw, reason, "self_inconsistent_vlm")
        return _gap_slot(slot_id, vq, cs, raw, reason, "unreadable_gap")
    if cs == "empty_blank":
        if raw is not None or chk is not None:
            return _gap_slot(slot_id, vq, cs, raw, reason, "self_inconsistent_vlm")
        return {
            "slot_id": slot_id, "status": "ok", "state_4": "empty", "decimal": None,
            "raw_lexeme": None, "visual_quality": vq, "cell_state": cs,
            "uncertainty_reason": reason, "gap_reason": None,
        }
    if cs == "dash_or_absent":
        if chk is not None:
            return _gap_slot(slot_id, vq, cs, raw, reason, "self_inconsistent_vlm")
        if raw is not None and raw.strip() and raw.strip() not in _DASH_TOKENS:
            return _gap_slot(slot_id, vq, cs, raw, reason, "self_inconsistent_vlm")
        return {
            "slot_id": slot_id, "status": "ok", "state_4": "absent", "decimal": None,
            "raw_lexeme": raw, "visual_quality": vq, "cell_state": cs,
            "uncertainty_reason": reason, "gap_reason": None,
        }
    if raw is None or chk is None:
        return _gap_slot(slot_id, vq, cs, raw, reason, "self_inconsistent_vlm")
    parsed = core_parse_decimal(raw)
    try:
        checked = Decimal(chk)
    except InvalidOperation:
        return _gap_slot(slot_id, vq, cs, raw, reason, "self_inconsistent_vlm")
    if parsed is None or parsed != checked:
        return _gap_slot(slot_id, vq, cs, raw, reason, "self_inconsistent_vlm")
    if cs == "explicit_zero":
        if parsed != Decimal("0"):
            return _gap_slot(slot_id, vq, cs, raw, reason, "self_inconsistent_vlm")
        return {
            "slot_id": slot_id, "status": "ok", "state_4": "zero", "decimal": Decimal("0"),
            "raw_lexeme": raw, "visual_quality": vq, "cell_state": cs,
            "uncertainty_reason": reason, "gap_reason": None,
        }
    return {
        "slot_id": slot_id, "status": "ok", "state_4": "present", "decimal": parsed,
        "raw_lexeme": raw, "visual_quality": vq, "cell_state": cs,
        "uncertainty_reason": reason, "gap_reason": None,
    }


def validate_observation_first_response(answer: Any, expected_slot_ids: Sequence[str]) -> list[dict[str, Any]]:
    require(type(answer) is dict and set(answer.keys()) == {"slots"}, "observation_first_envelope")
    raw_slots = answer["slots"]
    require(type(raw_slots) is list, "observation_first_slots_type")
    expected = list(expected_slot_ids)
    require(len(raw_slots) == len(expected), "som_bijection_mismatch")
    allowed = set(expected)
    seen: list[str] = []
    out: list[dict[str, Any]] = []
    for item in raw_slots:
        parsed = validate_observation_first_slot(item, allowed_slot_ids=allowed)
        seen.append(parsed["slot_id"])
        out.append(parsed)
    require(len(set(seen)) == len(seen) and set(seen) == allowed, "som_bijection_mismatch")
    return out


@dataclass(frozen=True)
class Packet:
    targets: tuple[str, ...]
    context: tuple[str, ...]
    text: str
    png: bytes = b""
    pdf: bytes = b""
    images: tuple[bytes, ...] = ()
    media_resolutions: tuple[str, ...] = ()
    response_mode: str = "targets"

    def all_images(self) -> tuple[bytes, ...]:
        return (self.png, *self.images) if self.png else self.images

    def resolution_for(self, idx: int) -> str:
        if idx < len(self.media_resolutions) and self.media_resolutions[idx] in VALID_MEDIA_RESOLUTIONS:
            return self.media_resolutions[idx]
        return "high"

    def active_schema(self) -> dict[str, Any]:
        if self.response_mode == "observation_first":
            return observation_first_batch_schema(self.targets)
        return schema(self.targets)

    def output_cap(self) -> int:
        return dynamic_output_cap(len(self.targets)) if self.response_mode == "observation_first" else 1200

    def instruction(self):
        require(
            self.targets
            and len(self.targets) <= 32
            and len(set(self.targets + self.context))
            == len(self.targets + self.context),
            "targets",
        )
        assert_no_forbidden_keys(None, context_keys=self.context)
        if self.text and self.text.lstrip().startswith("{"):
            try:
                parsed = strict(self.text.encode("utf-8"))
            except (ValueError, TypeError):
                parsed = None
            if isinstance(parsed, dict):
                assert_no_forbidden_keys(parsed)
        return encode(dict(targets=self.targets, context=self.context, text=self.text)).decode()

    def validate(self, answer):
        if self.response_mode == "observation_first":
            return validate_observation_first_response(answer, self.targets)
        require(type(answer) is dict and set(answer) == set(self.targets), "coverage")
        require(
            all(v is None or type(v) is str and 0 < len(v) <= 1024 for v in answer.values()),
            "lexeme",
        )
        return answer


def b64(body):
    return base64.b64encode(body).decode()


class Responses:
    path = "/v1/responses"

    def prepare(self, model, packet, files=()):
        content = [dict(type="input_text", text=packet.instruction())]
        for idx, img in enumerate(packet.all_images()):
            detail = "low" if packet.resolution_for(idx) == "low" else "high"
            content.append(dict(type="input_image", detail=detail, image_url="data:image/png;base64," + b64(img)))
        if packet.pdf and not files:
            content.append(dict(type="input_file", filename="001.pdf", file_data="data:application/pdf;base64," + b64(packet.pdf)))
        content.extend(dict(type="input_file", file_id=f) for f in files)
        return dict(
            model=model,
            store=False,
            max_output_tokens=packet.output_cap(),
            input=[dict(role="user", content=content)],
            text=dict(format=dict(type="json_schema", name="read_targets", strict=True, schema=packet.active_schema())),
        )

    def parse(self, body):
        require(body["status"] == "completed", "incomplete")
        (msg,) = body["output"]
        (part,) = msg["content"]
        require(msg["type"] == "message" and part["type"] == "output_text", "refusal")
        return strict(part["text"])


class Compatible:
    path = "/v1/chat/completions"

    def prepare(self, model, packet, files=()):
        require(not packet.pdf and not files, "unsupported")
        parts = [dict(type="text", text=packet.instruction())]
        for idx, img in enumerate(packet.all_images()):
            image_url: dict[str, Any] = {"url": "data:image/png;base64," + b64(img)}
            if packet.images or packet.media_resolutions:
                image_url["detail"] = packet.resolution_for(idx)
            parts.append(dict(type="image_url", image_url=image_url))
        body: dict[str, Any] = dict(model=model, messages=[dict(role="user", content=parts)], max_tokens=packet.output_cap())
        if packet.response_mode == "observation_first":
            body.update(temperature=0, seed=42, response_format=dict(type="json_schema", json_schema=dict(name="vlm_slots", strict=True, schema=packet.active_schema())))
        return body

    def parse(self, body):
        (choice,) = body["choices"]
        require(choice["finish_reason"] == "stop", "incomplete")
        return strict(choice["message"]["content"])


class Anthropic:
    path = "/v1/messages"

    def prepare(self, model, packet, files=()):
        require(not packet.pdf and not files, "unsupported")
        parts = [dict(type="text", text=packet.instruction())]
        for img in packet.all_images():
            parts.append(dict(type="image", source=dict(type="base64", media_type="image/png", data=b64(img))))
        body: dict[str, Any] = dict(model=model, max_tokens=packet.output_cap(), messages=[dict(role="user", content=parts)])
        if packet.response_mode == "observation_first":
            body["output_format"] = dict(type="json_schema", schema=packet.active_schema())
        return body

    def parse(self, body):
        (part,) = body["content"]
        require(body["stop_reason"] == "end_turn" and part["type"] == "text", "incomplete")
        return strict(part["text"])


class Gemini:
    path = "/v1beta/models"

    def prepare(self, model, packet, files=()):
        require(not packet.pdf and not files, "unsupported")
        parts: list[dict[str, Any]] = [dict(text=packet.instruction())]
        for idx, img in enumerate(packet.all_images()):
            parts.append(dict(inline_data=dict(mime_type="image/png", data=b64(img)), media_resolution=packet.resolution_for(idx)))
        return dict(
            model=model,
            contents=[dict(role="user", parts=parts)],
            generationConfig=dict(
                temperature=0,
                maxOutputTokens=packet.output_cap(),
                responseMimeType="application/json",
                responseSchema=packet.active_schema(),
            ),
        )

    def parse(self, body):
        (cand,) = body["candidates"]
        require(cand.get("finishReason") == "STOP", "incomplete")
        (part,) = cand["content"]["parts"]
        return strict(part["text"])


class Codex:
    def prepare(self, model, packet, files=()):
        require(not packet.pdf and not files, "unsupported")
        argv = [
            "codex", "exec", "--ephemeral", "--ignore-user-config", "--no-read-memories",
            "--no-subagents", "--web-search", "disabled", "--sandbox", "read-only",
            "--skip-git-repo-check", "--model", model, "--json",
            "--output-schema", "/in/schema.json", "-o", "/out/result.json",
        ]
        imgs = packet.all_images()
        for idx in range(len(imgs)):
            argv.extend(["--image", f"/in/{idx + 1:03d}.png"])
        return dict(argv=argv + ["-"], stdin=packet.instruction(), schema=packet.active_schema())

    def parse(self, body):
        events = [strict(line) for line in body["stdout"].splitlines()]
        require(
            body["exit"] == 0
            and [e["type"] for e in events] == ["thread.started", "turn.started", "item.completed", "turn.completed"],
            "sequence",
        )
        item = events[2]["item"]
        require(item["type"] == "agent_message" and item["text"] == body["file"] and body["fresh_regular_file"] is True, "final file")
        return strict(body["file"])


class Agy:
    def prepare(self, model, packet, files=()):
        require(not packet.pdf and not files, "unsupported")
        argv = [
            "agy", "-p", "Read only the assigned packet in /in/task.json",
            "--model", model, "--mode", "plan", "--sandbox", "--no-server",
            "--disable-slash-commands", "--print-timeout", "120s",
            "--output-format", "json", "--json-schema", "/in/schema.json", "--add-dir", "/in",
        ]
        return dict(argv=argv, task=packet.instruction(), schema=packet.active_schema())

    def parse(self, body):
        event = strict(body["stdout"])
        require(
            body["exit"] == 0 and event["status"] == "SUCCESS"
            and not event.get("error") and not event.get("timeout")
            and body["tool"] == "read_file" and body["range_ok"],
            "tool",
        )
        return event["structured_output"]


class Hub:
    path = "/v1/jobs"
    checks = {"image_delivery", "strict_json", "physical_log", "billing_ttl", "idempotency"}

    def prepare(self, model, packet, files=()):
        require(not packet.pdf and len(files) == int(bool(packet.png)) and len(set(files)) == len(files), "roles")
        return dict(
            execution_mode="async",
            messages=[dict(role="user", content=packet.instruction())],
            attachments=[dict(file_id=f, role="document") for f in files],
            target=dict(account_id="synthetic", model=model, failover_policy="none"),
            response_format=dict(
                type="json_schema",
                json_schema=dict(name="targets", strict=True, require_native_schema=True, schema=packet.active_schema()),
            ),
            max_repair_turns=0,
            allow_paid_fallback=False,
        )

    def parse(self, body):
        require(
            body["status"] == "succeeded" and body["recovered"] is False
            and body["attempts"] == 1 and body["raw_sha"] == sha(body["result"].encode()),
            "hub",
        )
        return strict(body["result"])


CHANNELS = {
    "responses": Responses(),
    "compatible": Compatible(),
    "anthropic": Anthropic(),
    "gemini": Gemini(),
    "codex": Codex(),
    "agy": Agy(),
    "hub-codex": Hub(),
    "hub-agy": Hub(),
}
