"""Optional GPU-profile VLM/OCR adapter (DeepSeek-OCR-2) and response parser."""

from __future__ import annotations

import base64
import io
import math
import time
from typing import Any

from adapters.common.loopback_http import LoopbackHttpClient

_VLM_STATUSES = frozenset({"OK", "GPU_UNAVAILABLE", "ENGINE_UNAVAILABLE", "OCR_EMPTY"})


def parse_vlm_response(payload: dict[str, Any]) -> tuple[str, tuple[dict[str, Any], ...], float, tuple[str, ...]]:
    """Parse structured DeepSeek-OCR-2 / local VLM response payload."""
    if not isinstance(payload, dict) or payload.get("status") not in _VLM_STATUSES:
        return "ENGINE_UNAVAILABLE", (), 0.0, ("invalid_vlm_response",)
    status = str(payload["status"])
    raw_obs = payload.get("observations") or ()
    observations = tuple(o for o in raw_obs if isinstance(o, dict))
    try:
        raw_conf = float(payload.get("confidence", 0.0))
    except (TypeError, ValueError):
        raw_conf = float("nan")
    if not math.isfinite(raw_conf):
        return "ENGINE_UNAVAILABLE", (), 0.0, ("non_finite_confidence",)
    conf = max(0.0, min(1.0, raw_conf))
    gaps = tuple(str(g) for g in (payload.get("gaps") or ()))
    if status == "OK" and not observations:
        return "OCR_EMPTY", (), 0.0, gaps + ("vlm_empty",)
    return status, observations, round(conf, 4), gaps


class DeepSeekGpuEngine:
    """Optional GPU-profile VLM/OCR adapter (DeepSeek-OCR-2); safe CPU fallback.

    Remote HTTP is never attempted unless both `gpu_available=True` and an explicit
    `endpoint` URL are supplied; `max_retries=0` keeps single-owner retry discipline (D07).
    """

    max_retries = 0

    def __init__(
        self,
        runner=None,
        *,
        gpu_available: bool = False,
        endpoint: str | None = None,
        version: str = "deepseek-ocr-2",
        timeout_s: float = 30.0,
        enabled: bool = True,
    ):
        from adapters.ocr.engines.registry import EngineSpec, EngineTier

        self._runner = runner
        self._gpu_available = gpu_available
        self.endpoint = endpoint
        self.timeout_s = timeout_s
        self.spec = EngineSpec("deepseek_ocr_2", version, EngineTier.GPU_VLM, requires_gpu=True, enabled=enabled)

    def _call_endpoint(self, request: Any) -> dict[str, Any]:
        image_b64: str | None = None
        if request.image is not None and hasattr(request.image, "save"):
            buf = io.BytesIO()
            request.image.save(buf, format="PNG", dpi=(request.dpi, request.dpi))
            png = buf.getvalue()
            if len(png) > (2 << 20):
                raise ValueError("image_too_large")
            image_b64 = base64.b64encode(png).decode("ascii")

        payload = dict(
            model=self.spec.version,
            source_sha=request.source_sha,
            page=request.page,
            crop_box=list(request.crop_box) if request.crop_box else None,
            dpi=request.dpi,
            address=request.address,
            image_b64=image_b64,
            max_retries=self.max_retries,
        )
        client = LoopbackHttpClient(self.endpoint or "", timeout_s=self.timeout_s, max_response_bytes=1 << 20)
        return client.post_json(payload)

    def run(self, request: Any) -> Any:
        from adapters.ocr.engines.registry import EngineResult

        if not self.spec.enabled:
            return EngineResult(
                self.spec.engine_id,
                self.spec.version,
                "DISABLED",
                confidence=0.0,
                gaps=(f"{self.spec.engine_id}_disabled",),
            )
        if not self._gpu_available or (self._runner is None and not self.endpoint):
            return EngineResult(
                self.spec.engine_id,
                self.spec.version,
                "GPU_UNAVAILABLE",
                confidence=0.0,
                gaps=("gpu_unavailable",),
            )
        start = time.monotonic_ns()
        try:
            raw = self._runner(request) if self._runner is not None else self._call_endpoint(request)
        except Exception as exc:
            elapsed = (time.monotonic_ns() - start) // 1_000_000
            return EngineResult(
                self.spec.engine_id,
                self.spec.version,
                "GPU_UNAVAILABLE",
                confidence=0.0,
                gaps=("gpu_unavailable", type(exc).__name__),
                elapsed_ms=elapsed,
            )
        elapsed = (time.monotonic_ns() - start) // 1_000_000
        if isinstance(raw, EngineResult):
            return raw
        status, observations, conf, gaps = parse_vlm_response(raw)
        return EngineResult(
            self.spec.engine_id,
            self.spec.version,
            status,
            observations=observations,
            confidence=conf,
            gaps=gaps,
            elapsed_ms=elapsed,
        )
