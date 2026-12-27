"""Gemini generateContent wire codec with per-image media_resolution and responseSchema."""

from __future__ import annotations

import base64
from typing import Any

from adapters.wire import require, strict


def _b64(body: bytes) -> str:
    return base64.b64encode(body).decode()


class Gemini:
    """Gemini /v1beta/models wire codec with deterministic temperature=0 and responseSchema."""

    codec_id = "gemini"
    path = "/v1beta/models"

    def prepare(self, model: str, packet: Any, files: Any = ()) -> dict[str, Any]:
        require(not packet.pdf and not files, "unsupported")
        parts: list[dict[str, Any]] = [dict(text=packet.instruction())]
        for idx, img in enumerate(packet.all_images()):
            parts.append(
                dict(
                    inline_data=dict(mime_type="image/png", data=_b64(img)),
                    media_resolution=packet.resolution_for(idx),
                )
            )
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

    def parse(self, body: dict[str, Any]) -> Any:
        (cand,) = body["candidates"]
        require(cand.get("finishReason") == "STOP", "incomplete")
        (part,) = cand["content"]["parts"]
        return strict(part["text"])


__all__ = ["Gemini"]
