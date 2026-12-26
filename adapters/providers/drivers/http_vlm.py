"""SSRF-safe HTTPS VLM driver wrapping OpenAIResponses/Anthropic/CompatibleVllm transports."""

from __future__ import annotations

from collections.abc import Mapping
import hashlib
import os
import time
from typing import Any
from urllib.parse import urlparse

from adapters.providers.drivers.base import validate_driver_output
from adapters.providers.media import PreparedMedia
from adapters.providers.models import AgentProfile, AgentProvenance, AgentResponse
from adapters.providers.protocol import Anthropic, Compatible, Packet, Responses
from adapters.providers.tasks import TaskSpec
from adapters.providers.transports.transport import (
    AnthropicTransport,
    CompatibleVllmTransport,
    OpenAIResponsesTransport,
    TransportPolicy,
)

_CODEC_MAP = {
    "openai_responses": (Responses, OpenAIResponsesTransport),
    "anthropic": (Anthropic, AnthropicTransport),
    "compatible_vllm": (Compatible, CompatibleVllmTransport),
}


class HttpVlmDriver:
    """Unified SSRF-hardened HTTPS driver (reads API key only from env var name)."""

    max_retries: int = 0

    def __init__(self, driver_id: str) -> None:
        if driver_id not in _CODEC_MAP:
            raise ValueError(f"unsupported_http_driver:{driver_id}")
        self.driver_id = driver_id
        codec_cls, transport_cls = _CODEC_MAP[driver_id]
        self._codec = codec_cls()
        self._transport_cls = transport_cls

    def is_available(self, profile: AgentProfile) -> tuple[bool, str | None]:
        if not profile.endpoint:
            return False, "http_endpoint_missing"
        if not profile.allowed_hosts:
            return False, "http_allowed_hosts_missing"
        if not profile.api_key_env or not os.environ.get(profile.api_key_env):
            return False, "api_key_env_unset"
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
            return AgentResponse("ENGINE_UNAVAILABLE", gaps=(reason or "http_unavailable",))
        assert profile.endpoint is not None and profile.api_key_env is not None
        api_key = os.environ[profile.api_key_env]
        parsed_url = urlparse(profile.endpoint)
        host = parsed_url.hostname or ""
        port = parsed_url.port or 443
        policy = TransportPolicy(
            enabled=True,
            allowed_hosts=profile.allowed_hosts,
            timeout_s=profile.timeout_s,
            max_retries=0,
            require_zdr=True,
            max_response_bytes=profile.input_limits.max_output_bytes,
        )
        transport = self._transport_cls(policy, host, api_key, port=port)
        primary = media.image_bytes_list[0] if media.image_bytes_list else b""
        extras = media.image_bytes_list[1:] if len(media.image_bytes_list) > 1 else ()
        packet = Packet(
            targets=targets,
            context=(),
            text=rendered_prompt,
            png=primary,
            images=extras,
            response_mode=task_spec.response_mode,
        )
        body = self._codec.prepare(profile.model, packet)
        send_key = hashlib.sha256(f"{profile.profile_id}:{media.input_sha256}".encode("utf-8")).hexdigest()[:32]
        try:
            raw_resp = transport.send(self._codec.path, body, send_key)
            decoded = self._codec.parse(raw_resp)
            parsed = validate_driver_output(decoded, task_spec, schema_doc, targets)
            reported = raw_resp.get("model") if isinstance(raw_resp.get("model"), str) else None
        except Exception as exc:
            elapsed_ms = (time.monotonic_ns() - start) // 1_000_000
            return AgentResponse(
                "HTTP_ERROR",
                gaps=(f"{self.driver_id}_error:{type(exc).__name__}",),
                provenance=AgentProvenance(
                    driver=self.driver_id,
                    profile_id=profile.profile_id,
                    model=profile.model,
                    model_family=profile.model_family,
                    effort=profile.effort,
                    input_sha256=media.input_sha256,
                    schema_sha256=schema_sha,
                    latency_ms=elapsed_ms,
                ),
            )
        elapsed_ms = (time.monotonic_ns() - start) // 1_000_000
        prov = AgentProvenance(
            driver=self.driver_id,
            profile_id=profile.profile_id,
            model=profile.model,
            model_family=profile.model_family,
            effort=profile.effort,
            reported_model=reported,
            model_verified=(reported == profile.model) if reported else False,
            model_identity_source="reported" if reported else "request_arg_only",
            input_sha256=media.input_sha256,
            schema_sha256=schema_sha,
            latency_ms=elapsed_ms,
            unit="USD-8",
            usage=1,
        )
        if reported is not None and profile.verify_model_identity and reported != profile.model:
            return AgentResponse("MODEL_MISMATCH", data=parsed, provenance=prov, gaps=("model_identity_mismatch",))
        return AgentResponse("OK", data=parsed, provenance=prov)
