"""Offline vLLM GPU VLM adapter (PaddleOCR-VL-1.6/1.8 + Qwen3-VL-4B/8B-Instruct).

Enforces strictly `-Instruct` (no `-Thinking`), temperature=0, seed=42, logprobs=5,
guided_json, fixed max_pixels, dynamic max_tokens, n-gram repetition guard, and
Blind-First FORBIDDEN_KEYS rejection.
"""

from __future__ import annotations

import base64
from collections import Counter
from dataclasses import dataclass
import io
import json
import math
import time
from typing import Any
from urllib.parse import urlparse
import urllib.request

from adapters.ocr.cascade.evidence import AnchorLeakError, assert_no_forbidden_keys
from adapters.providers.protocol import dynamic_output_cap

_FORBIDDEN_MODEL_MARKERS = ("-thinking", "_thinking", "/thinking", " thinking")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_VLM_STATUSES = frozenset({"OK", "GPU_UNAVAILABLE", "ENGINE_UNAVAILABLE", "OCR_EMPTY"})


def is_forbidden_thinking_model(model_name: str) -> bool:
    """Return True if `model_name` denotes a forbidden reasoning/thinking variant."""
    low = (model_name or "").strip().lower()
    return any(marker in low for marker in _FORBIDDEN_MODEL_MARKERS) or low.endswith("thinking")


def detect_ngram_repetition(text: str, *, n: int = 4, max_repeats: int = 3) -> bool:
    """Detect degenerate n-gram repetition loops in VLM text output."""
    if not text or n <= 0 or max_repeats <= 0:
        return False
    tokens = text.split()
    if len(tokens) >= n * max_repeats:
        grams = [tuple(tokens[i : i + n]) for i in range(len(tokens) - n + 1)]
        if grams and Counter(grams).most_common(1)[0][1] >= max_repeats:
            return True
    char_n = max(4, n * 2)
    if len(text) >= char_n * max_repeats:
        cgrams = [text[i : i + char_n] for i in range(len(text) - char_n + 1)]
        if cgrams and Counter(cgrams).most_common(1)[0][1] >= max_repeats * 2:
            return True
    return False


def dynamic_max_tokens(slot_count: int) -> int:
    """Compute bounded dynamic max_tokens: 15 + 65 * n_slots."""
    return dynamic_output_cap(slot_count)


@dataclass(frozen=True)
class VlmGpuConfig:
    """Pinned offline vLLM decoding contract for L3a/L3b local GPU models."""

    engine_id: str = "vlm_gpu"
    model: str = "Qwen/Qwen3-VL-8B-Instruct"
    role: str = "l3b_arbiter"  # "l3a_structural" | "l3b_arbiter"
    endpoint: str | None = None
    max_pixels: int = 1_003_520
    temperature: int = 0
    seed: int = 42
    logprobs: int = 5
    guided_json: bool = True
    timeout_s: float = 30.0
    ngram_n: int = 4
    ngram_max_repeats: int = 3
    enabled: bool = False

    def __post_init__(self) -> None:
        if is_forbidden_thinking_model(self.model):
            raise ValueError(f"thinking_model_forbidden:{self.model}")
        if self.role not in ("l3a_structural", "l3b_arbiter"):
            raise ValueError(f"invalid_vlm_role:{self.role}")
        if self.temperature != 0:
            raise ValueError("vlm_temperature_must_be_zero")
        if self.max_pixels <= 0:
            raise ValueError("invalid_max_pixels")
        if self.logprobs < 0:
            raise ValueError("invalid_logprobs")
        if self.timeout_s <= 0 or self.timeout_s > 600:
            raise ValueError("invalid_timeout_s")


def _parse_payload(
    payload: dict[str, Any],
    *,
    ngram_n: int = 4,
    ngram_max_repeats: int = 3,
) -> tuple[str, tuple[dict[str, Any], ...], float, tuple[str, ...]]:
    if not isinstance(payload, dict) or payload.get("status") not in _VLM_STATUSES:
        return "ENGINE_UNAVAILABLE", (), 0.0, ("invalid_vlm_response",)
    status = str(payload["status"])
    raw_obs = payload.get("observations") or ()
    observations = tuple(o for o in raw_obs if isinstance(o, dict))
    for obs in observations:
        text = obs.get("text")
        if isinstance(text, str) and detect_ngram_repetition(text, n=ngram_n, max_repeats=ngram_max_repeats):
            return "ENGINE_UNAVAILABLE", observations, 0.0, ("vlm_repetition_loop",)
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


class VlmGpuEngine:
    """Loopback-only offline vLLM GPU adapter (max_retries=0, zero paid fallback)."""

    max_retries = 0

    def __init__(
        self,
        config: VlmGpuConfig | None = None,
        *,
        runner=None,
        gpu_available: bool = False,
        endpoint: str | None = None,
        engine_id: str | None = None,
        model: str | None = None,
        role: str | None = None,
        timeout_s: float = 30.0,
        enabled: bool = True,
    ) -> None:
        from adapters.ocr.engines.registry import EngineSpec, EngineTier

        if config is None:
            config = VlmGpuConfig(
                engine_id=engine_id or "vlm_gpu",
                model=model or "Qwen/Qwen3-VL-8B-Instruct",
                role=role or "l3b_arbiter",
                endpoint=endpoint,
                timeout_s=timeout_s,
                enabled=enabled,
            )
        self.config = config
        self._runner = runner
        self._gpu_available = gpu_available
        self.endpoint = endpoint if endpoint is not None else config.endpoint
        self.timeout_s = config.timeout_s
        self.spec = EngineSpec(
            config.engine_id,
            config.model,
            EngineTier.GPU_VLM,
            requires_gpu=True,
            enabled=config.enabled,
        )

    def _call_endpoint(self, request) -> dict[str, Any]:
        parsed = urlparse(self.endpoint or "")
        if (
            parsed.scheme != "http"
            or parsed.hostname not in _LOOPBACK_HOSTS
            or parsed.username
            or parsed.password
        ):
            raise ValueError("unsafe_or_missing_endpoint")

        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None

        assert_no_forbidden_keys(request.metadata or {})
        slot_count = int((request.metadata or {}).get("slot_count", 1))
        image_b64: str | None = None
        if request.image is not None and hasattr(request.image, "save"):
            buf = io.BytesIO()
            request.image.save(buf, format="PNG", dpi=(request.dpi, request.dpi))
            png = buf.getvalue()
            if len(png) > (2 << 20):
                raise ValueError("image_too_large")
            image_b64 = base64.b64encode(png).decode("ascii")

        body_obj: dict[str, Any] = {
            "model": self.config.model,
            "role": self.config.role,
            "source_sha": request.source_sha,
            "page": request.page,
            "crop_box": list(request.crop_box) if request.crop_box else None,
            "dpi": request.dpi,
            "address": request.address,
            "image_b64": image_b64,
            "temperature": self.config.temperature,
            "seed": self.config.seed,
            "logprobs": self.config.logprobs,
            "guided_json": self.config.guided_json,
            "max_pixels": self.config.max_pixels,
            "slot_count": max(1, slot_count),
            "max_tokens": dynamic_max_tokens(slot_count),
            "max_retries": self.max_retries,
            "blind_pixels_only": True,
        }
        assert_no_forbidden_keys(body_obj)
        req = urllib.request.Request(
            self.endpoint,
            data=json.dumps(body_obj).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept-Encoding": "identity"},
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
        with opener.open(req, timeout=self.timeout_s) as resp:
            data = resp.read((1 << 20) + 1)
        if len(data) > (1 << 20):
            raise ValueError("response_too_large")
        return json.loads(data.decode("utf-8"))

    def run(self, request):
        from adapters.ocr.engines.registry import EngineResult

        if not self.spec.enabled:
            return EngineResult(
                self.spec.engine_id, self.spec.version, "DISABLED",
                confidence=0.0, gaps=(f"{self.spec.engine_id}_disabled",),
            )
        if not self._gpu_available or (self._runner is None and not self.endpoint):
            return EngineResult(
                self.spec.engine_id, self.spec.version, "GPU_UNAVAILABLE",
                confidence=0.0, gaps=("gpu_unavailable",),
            )
        assert_no_forbidden_keys(request.metadata or {})
        start = time.monotonic_ns()
        try:
            raw = self._runner(request) if self._runner is not None else self._call_endpoint(request)
        except AnchorLeakError:
            raise
        except Exception as exc:
            elapsed = (time.monotonic_ns() - start) // 1_000_000
            return EngineResult(
                self.spec.engine_id, self.spec.version, "GPU_UNAVAILABLE",
                confidence=0.0, gaps=("gpu_unavailable", type(exc).__name__), elapsed_ms=elapsed,
            )
        elapsed = (time.monotonic_ns() - start) // 1_000_000
        if isinstance(raw, EngineResult):
            return raw
        status, observations, conf, gaps = _parse_payload(
            raw, ngram_n=self.config.ngram_n, ngram_max_repeats=self.config.ngram_max_repeats,
        )
        return EngineResult(
            self.spec.engine_id, self.spec.version, status,
            observations=observations, confidence=conf, gaps=gaps, elapsed_ms=elapsed,
        )
