"""Loopback GPU VLM driver (Qwen3-VL / PaddleOCR-VL) with SSRF-hardened LoopbackHttpClient."""

from __future__ import annotations

import json
import time
import urllib.error
from collections.abc import Mapping
from typing import Any

from adapters.common.loopback_http import (
    LoopbackHttpClient,
    detect_ngram_repetition,
    is_forbidden_thinking_model,
    validate_loopback_url,
)
from adapters.providers.drivers.base import validate_driver_output
from adapters.providers.media import PreparedMedia
from adapters.providers.models import (
    AgentProfile,
    AgentProvenance,
    AgentResponse,
    AvailabilityStatus,
)
from adapters.providers.protocol import b64
from adapters.providers.tasks import TaskSpec


class LocalGpuVlmDriver:
    """Loopback-only offline GPU VLM driver wrapping vLLM-style local endpoints."""

    driver_id = "local_vlm_gpu"
    max_retries: int = 0

    def check_availability(self, profile: AgentProfile) -> AvailabilityStatus:
        if is_forbidden_thinking_model(profile.model):
            return AvailabilityStatus.forbidden("forbidden_thinking_model")
        if not profile.endpoint:
            return AvailabilityStatus.misconfigured("gpu_endpoint_missing")
        try:
            validate_loopback_url(profile.endpoint)
        except ValueError:
            return AvailabilityStatus.forbidden("gpu_endpoint_not_loopback")
        return AvailabilityStatus.ok()

    def is_available(self, profile: AgentProfile) -> tuple[bool, str | None]:
        st = self.check_availability(profile)
        return st.available, st.reason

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
        avail = self.check_availability(profile)
        if not avail.available:
            return AgentResponse("GPU_UNAVAILABLE", gaps=(avail.reason or "gpu_unavailable",))
        if profile.endpoint is None:
            raise RuntimeError("gpu_endpoint_missing")

        content: list[dict[str, Any]] = [{"type": "text", "text": rendered_prompt}]
        for raw_png in media.image_bytes_list:
            content.append({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64(raw_png)}"}})
        body = {
            "model": profile.model,
            "temperature": 0,
            "seed": 42,
            "logprobs": True,
            "top_logprobs": 5,
            "guided_json": schema_doc,
            "messages": [{"role": "user", "content": content}],
        }
        try:
            client = LoopbackHttpClient(
                profile.endpoint,
                timeout_s=profile.timeout_s,
                max_response_bytes=profile.input_limits.max_output_bytes,
            )
            envelope = client.post_json(body)
            elapsed_ms = (time.monotonic_ns() - start) // 1_000_000
            raw_text = ""
            if isinstance(envelope.get("choices"), list) and envelope["choices"]:
                msg = envelope["choices"][0].get("message") or {}
                raw_text = str(msg.get("content") or "")
            elif isinstance(envelope.get("text"), str):
                raw_text = envelope["text"]
            if detect_ngram_repetition(raw_text, n=4, max_repeats=4):
                return AgentResponse("INVALID_OUTPUT", gaps=("ngram_repetition_loop",))
            decoded = json.loads(raw_text) if raw_text else envelope.get("output")
            parsed = validate_driver_output(decoded, task_spec, schema_doc, targets)
            raw_model = envelope.get("model")
            reported = raw_model.strip() if isinstance(raw_model, str) and raw_model.strip() else None
        except (urllib.error.URLError, TimeoutError, OSError):
            return AgentResponse("GPU_UNAVAILABLE", gaps=("gpu_unavailable",))
        except Exception as exc:
            if str(exc) == "response_too_large":
                return AgentResponse("INVALID_OUTPUT", gaps=("gpu_output_limit",))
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
        if reported is None and profile.require_reported_model:
            return AgentResponse("MODEL_UNVERIFIED", data=parsed, provenance=prov, gaps=("model_identity_unreported",))
        return AgentResponse("OK", data=parsed, provenance=prov)
