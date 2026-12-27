"""OpenAI Responses and OpenAI-compatible Chat Completions wire codecs."""

from __future__ import annotations

import base64
from typing import Any

from adapters.wire import require, strict


def _b64(body: bytes) -> str:
    return base64.b64encode(body).decode()


class Responses:
    """OpenAI /v1/responses strict JSON Schema wire codec (store=False enforced)."""

    codec_id = "responses"
    path = "/v1/responses"

    def prepare(self, model: str, packet: Any, files: Any = ()) -> dict[str, Any]:
        content: list[dict[str, Any]] = [dict(type="input_text", text=packet.instruction())]
        for idx, img in enumerate(packet.all_images()):
            detail = "low" if packet.resolution_for(idx) == "low" else "high"
            content.append(
                dict(type="input_image", detail=detail, image_url="data:image/png;base64," + _b64(img))
            )
        if packet.pdf and not files:
            content.append(
                dict(
                    type="input_file",
                    filename="001.pdf",
                    file_data="data:application/pdf;base64," + _b64(packet.pdf),
                )
            )
        content.extend(dict(type="input_file", file_id=f) for f in files)
        return dict(
            model=model,
            store=False,
            max_output_tokens=packet.output_cap(),
            input=[dict(role="user", content=content)],
            text=dict(
                format=dict(
                    type="json_schema",
                    name="read_targets",
                    strict=True,
                    schema=packet.active_schema(),
                )
            ),
        )

    def parse(self, body: dict[str, Any]) -> Any:
        require(body["status"] == "completed", "incomplete")
        (msg,) = body["output"]
        (part,) = msg["content"]
        require(msg["type"] == "message" and part["type"] == "output_text", "refusal")
        return strict(part["text"])


class Compatible:
    """OpenAI-compatible /v1/chat/completions wire codec (vLLM / compatible gateways)."""

    codec_id = "compatible"
    path = "/v1/chat/completions"

    def prepare(self, model: str, packet: Any, files: Any = ()) -> dict[str, Any]:
        require(not packet.pdf and not files, "unsupported")
        parts: list[dict[str, Any]] = [dict(type="text", text=packet.instruction())]
        for idx, img in enumerate(packet.all_images()):
            image_url: dict[str, Any] = {"url": "data:image/png;base64," + _b64(img)}
            if packet.images or packet.media_resolutions:
                image_url["detail"] = packet.resolution_for(idx)
            parts.append(dict(type="image_url", image_url=image_url))
        body: dict[str, Any] = dict(
            model=model,
            messages=[dict(role="user", content=parts)],
            max_tokens=packet.output_cap(),
        )
        if packet.response_mode in ("observation_first", "json_schema") or packet.schema_override is not None:
            schema_name = "vlm_slots" if packet.response_mode == "observation_first" else "structured_output"
            body.update(
                temperature=0,
                seed=42,
                response_format=dict(
                    type="json_schema",
                    json_schema=dict(name=schema_name, strict=True, schema=packet.active_schema()),
                ),
            )
        return body

    def parse(self, body: dict[str, Any]) -> Any:
        (choice,) = body["choices"]
        require(choice["finish_reason"] == "stop", "incomplete")
        return strict(choice["message"]["content"])


__all__ = ["Compatible", "Responses"]
