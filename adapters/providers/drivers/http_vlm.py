"""SSRF-safe HTTPS VLM driver wrapping OpenAIResponses/Anthropic/CompatibleVllm/Gemini transports."""

from __future__ import annotations

import hashlib
import os
import time
from collections.abc import Mapping
from typing import Any

from adapters.providers.codecs import CodecRegistry, default_codec_registry
from adapters.providers.drivers.base import validate_driver_output
from adapters.providers.media import PreparedMedia
from adapters.providers.models import (
    AgentProfile,
    AgentProvenance,
    AgentResponse,
    AvailabilityStatus,
)
from adapters.providers.protocol import Packet
from adapters.providers.tasks import TaskSpec
from adapters.providers.transports.transport import (
    AnthropicTransport,
    CompatibleVllmTransport,
    GeminiTransport,
    HttpsTransport,
    OpenAIResponsesTransport,
    TransportPolicy,
)

_HTTP_DRIVER_BINDINGS: dict[str, tuple[str, type[HttpsTransport]]] = {
    "openai_responses": ("responses", OpenAIResponsesTransport),
    "anthropic": ("anthropic", AnthropicTransport),
    "compatible_vllm": ("compatible", CompatibleVllmTransport),
    "gemini": ("gemini", GeminiTransport),
}


class HttpVlmDriver:
    """Unified SSRF-hardened HTTPS driver (reads API key only from env var name)."""

    max_retries: int = 0

    def __init__(
        self,
        driver_id: str,
        *,
        codec_registry: CodecRegistry | None = None,
        transport_cls: type[HttpsTransport] | None = None,
        cafile: str | None = None,
        allow_loopback_for_tests: bool = False,
    ) -> None:
        if driver_id not in _HTTP_DRIVER_BINDINGS and transport_cls is None:
            raise ValueError(f"unsupported_http_driver:{driver_id}")
        self.driver_id = driver_id
        codecs = codec_registry if codec_registry is not None else default_codec_registry()
        codec_id, default_transport = _HTTP_DRIVER_BINDINGS.get(driver_id, (driver_id, HttpsTransport))
        self._codec = codecs.get(codec_id)
        self._transport_cls = transport_cls if transport_cls is not None else default_transport
        self._cafile = cafile
        self._allow_loopback_for_tests = allow_loopback_for_tests

    def check_availability(self, profile: AgentProfile) -> AvailabilityStatus:
        if not profile.endpoint:
            return AvailabilityStatus.misconfigured("http_endpoint_missing")
        if not profile.allowed_hosts:
            return AvailabilityStatus.misconfigured("http_allowed_hosts_missing")
        if not profile.api_key_env or not os.environ.get(profile.api_key_env):
            return AvailabilityStatus.unavailable("api_key_env_unset")
        return AvailabilityStatus.ok()

    def is_available(self, profile: AgentProfile) -> tuple[bool, str | None]:
        st = self.check_availability(profile)
        return st.available, st.reason

    def _build_packet(
        self,
        task_spec: TaskSpec,
        media: PreparedMedia,
        rendered_prompt: str,
        schema_doc: dict[str, Any],
        targets: tuple[str, ...],
    ) -> Packet:
        primary = media.image_bytes_list[0] if media.image_bytes_list else b""
        extras = media.image_bytes_list[1:] if len(media.image_bytes_list) > 1 else ()
        pdf_bytes = media.pdf_path.read_bytes() if (media.pdf_path is not None and media.pdf_path.is_file()) else b""
        schema_override = schema_doc if task_spec.response_mode == "json_schema" else None
        return Packet(
            targets=targets,
            context=(),
            text=rendered_prompt,
            png=primary,
            pdf=pdf_bytes,
            images=extras,
            response_mode=task_spec.response_mode,
            schema_override=schema_override,
        )

    def _error_provenance(
        self,
        profile: AgentProfile,
        media: PreparedMedia,
        schema_sha: str,
        elapsed_ms: int,
    ) -> AgentProvenance:
        return AgentProvenance(
            driver=self.driver_id,
            profile_id=profile.profile_id,
            model=profile.model,
            model_family=profile.model_family,
            effort=profile.effort,
            input_sha256=media.input_sha256,
            schema_sha256=schema_sha,
            latency_ms=elapsed_ms,
            unit="USD-8",
            usage=1,
        )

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
            return AgentResponse("ENGINE_UNAVAILABLE", gaps=(avail.reason or "http_unavailable",))
        if profile.endpoint is None or profile.api_key_env is None:
            raise RuntimeError("http_profile_incomplete")
        api_key = os.environ[profile.api_key_env]
        policy = TransportPolicy(
            enabled=True,
            allowed_hosts=profile.allowed_hosts,
            timeout_s=profile.timeout_s,
            max_retries=0,
            require_zdr=True,
            max_response_bytes=profile.input_limits.max_output_bytes,
            cafile=self._cafile,
            allow_loopback_for_tests=self._allow_loopback_for_tests,
        )
        send_key = hashlib.sha256(f"{profile.profile_id}:{media.input_sha256}".encode()).hexdigest()[:32]
        try:
            transport = self._transport_cls(profile.endpoint, api_key, policy)
            packet = self._build_packet(task_spec, media, rendered_prompt, schema_doc, targets)
            body = self._codec.prepare(profile.model, packet)
            raw_resp = transport.send(self._codec.path, body, send_key)
            decoded = self._codec.parse(raw_resp)
            parsed = validate_driver_output(decoded, task_spec, schema_doc, targets)
            raw_model = raw_resp.get("model") or raw_resp.get("modelVersion")
            reported = raw_model.strip() if isinstance(raw_model, str) and raw_model.strip() else None
        except Exception as exc:
            elapsed_ms = (time.monotonic_ns() - start) // 1_000_000
            return AgentResponse(
                "HTTP_ERROR",
                gaps=(f"{self.driver_id}_error:{type(exc).__name__}",),
                provenance=self._error_provenance(profile, media, schema_sha, elapsed_ms),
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
            return AgentResponse("IDENTITY_MISMATCH", data=parsed, provenance=prov, gaps=("model_identity_mismatch",))
        if reported is None and profile.require_reported_model:
            return AgentResponse("IDENTITY_MISMATCH", data=parsed, provenance=prov, gaps=("model_identity_unreported",))
        return AgentResponse("OK", data=parsed, provenance=prov)
