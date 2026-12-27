"""Anthropic Messages API wire codec."""

from __future__ import annotations

import base64
from typing import Any

from adapters.wire import require, strict


def _b64(body: bytes) -> str:
    return base64.b64encode(body).decode()


class Anthropic:
    """Anthropic /v1/messages wire codec with optional structured JSON Schema output_format."""

    codec_id = "anthropic"
    path = "/v1/messages"

    def prepare(self, model: str, packet: Any, files: Any = ()) -> dict[str, Any]:
        require(not packet.pdf and not files, "unsupported")
        parts: list[dict[str, Any]] = [dict(type="text", text=packet.instruction())]
        for img in packet.all_images():
            parts.append(dict(type="image", source=dict(type="base64", media_type="image/png", data=_b64(img))))
        body: dict[str, Any] = dict(
            model=model,
            max_tokens=packet.output_cap(),
            messages=[dict(role="user", content=parts)],
        )
        if packet.response_mode in ("observation_first", "json_schema") or packet.schema_override is not None:
            body["output_format"] = dict(type="json_schema", schema=packet.active_schema())
        return body

    def parse(self, body: dict[str, Any]) -> Any:
        (part,) = body["content"]
        require(body["stop_reason"] == "end_turn" and part["type"] == "text", "incomplete")
        return strict(part["text"])


__all__ = ["Anthropic"]
