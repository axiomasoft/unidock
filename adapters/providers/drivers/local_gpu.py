"""Loopback GPU VLM driver (Qwen3-VL / PaddleOCR-VL) with -Thinking ban and max_retries=0."""

from __future__ import annotations

from collections.abc import Mapping
import io
import json
import os
import time
from typing import Any
from urllib.parse import urlparse
import urllib.error
import urllib.request

from adapters.providers.drivers.base import validate_driver_output
from adapters.providers.media import PreparedMedia
from adapters.providers.models import AgentProfile, AgentProvenance, AgentResponse
from adapters.providers.protocol import b64
from adapters.providers.tasks import TaskSpec

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _is_forbidden_thinking_model(model: str) -> bool:
    return "thinking" in (model or "").lower()


def _has_ngram_repetition(text: str, *, n: int = 4, min_repeats: int = 4) -> bool:
    tokens = text.split()
    if len(tokens) < n * min_repeats:
        return False
    counts: dict[tuple[str, ...], int] = {}
    for i in range(len(tokens) - n + 1):
        gram = tuple(tokens[i : i + n])
        counts[gram] = counts.get(gram, 0) + 1
        if counts[gram] >= min_repeats:
            return True
    return False


class LocalGpuVlmDriver:
    """Loopback-only offline GPU VLM driver wrapping vLLM-style local endpoints."""

    driver_id = "local_vlm_gpu"
    max_retries: int = 0

    def is_available(self, profile: AgentProfile) -> tuple[bool, str | None]:
        if _is_forbidden_thinking_model(profile.model):
            return False, "forbidden_thinking_model"
        if not profile.endpoint:
            return False, "gpu_endpoint_missing"
        host = (urlparse(profile.endpoint).hostname or "").lower()
        if host not in _LOOPBACK_HOSTS:
            return False, "gpu_endpoint_not_loopback"
        return True, None

    def execute(
        self,
        profile: AgentProfile,
        task_spec: TaskSpec,
        media: PreparedMedia,
        rendered_prompt: str,
        schema_doc: dict[str, Any],
        schema_sha: str,
        *,
        targets: tuple[str, ...] = ("value",),
        task_meta: Mapping[str, Any] | None = None,
    ) -> AgentResponse:
        del task_meta
        start = time.monotonic_ns()
        ok, reason = self.is_available(profile)
        if not ok:
            return AgentResponse("GPU_UNAVAILABLE", gaps=(reason or "gpu_unavailable",))
        assert profile.endpoint is not None

        content: list[dict[str, Any]] = [{"type": "text", "text": rendered_prompt}]
        for raw_png in media.image_bytes_list:
            content.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/png;base64,{b64(raw_png)}"},
                }
            )
        body = {
            "model": profile.model,
            "temperature": 0,
            "seed": 42,
            "logprobs": True,
            "top_logprobs": 5,
            "guided_json": schema_doc,
            "messages": [{"role": "user", "content": content}],
        }
        req = urllib.request.Request(
            profile.endpoint,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept-Encoding": "identity"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=profile.timeout_s) as resp:
                raw_resp = resp.read(profile.input_limits.max_output_bytes + 1)
            elapsed_ms = (time.monotonic_ns() - start) // 1_000_000
            if len(raw_resp) > profile.input_limits.max_output_bytes:
                return AgentResponse("INVALID_OUTPUT", gaps=("gpu_output_limit",))
            envelope = json.loads(raw_resp.decode("utf-8"))
            raw_text = ""
            if isinstance(envelope.get("choices"), list) and envelope["choices"]:
                msg = envelope["choices"][0].get("message") or {}
                raw_text = str(msg.get("content") or "")
            elif isinstance(envelope.get("text"), str):
                raw_text = envelope["text"]
            if _has_ngram_repetition(raw_text):
                return AgentResponse("INVALID_OUTPUT", gaps=("ngram_repetition_loop",))
            decoded = json.loads(raw_text) if raw_text else envelope.get("output")
            parsed = validate_driver_output(decoded, task_spec, schema_doc, targets)
            reported = envelope.get("model") if isinstance(envelope.get("model"), str) else None
        except (urllib.error.URLError, TimeoutError, OSError):
            elapsed_ms = (time.monotonic_ns() - start) // 1_000_000
            return AgentResponse("GPU_UNAVAILABLE", gaps=("gpu_unavailable",))
        except Exception as exc:
            elapsed_ms = (time.monotonic_ns() - start) // 1_000_000
            return AgentResponse("INVALID_OUTPUT", gaps=(f"gpu_invalid_output:{type(exc).__name__}",))

        prov = AgentProvenance(
            driver=self.driver_id,
            profile_id=profile.profile_id,
            model=profile.model,
            model_family=profile.model_family,
            effort=profile.effort,
            reported_model=reported,
            model_verified=(reported == profile.model) if reported else False,
            model_identity_source="reported" if reported else "endpoint_arg_only",
            input_sha256=media.input_sha256,
            schema_sha256=schema_sha,
            latency_ms=elapsed_ms,
            unit="launch",
            usage=1,
            cost_usd8=0,
        )
        if reported is not None and profile.verify_model_identity and reported != profile.model:
            return AgentResponse("MODEL_MISMATCH", data=parsed, provenance=prov, gaps=("model_identity_mismatch",))
        return AgentResponse("OK", data=parsed, provenance=prov)
