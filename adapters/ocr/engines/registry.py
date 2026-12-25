"""Pluggable OCR/VLM/agent engine registry with explicit GPU/CPU capability checks."""
from dataclasses import dataclass, field
from enum import Enum
import math
import time
from typing import Any, Protocol, runtime_checkable


class EngineTier(str, Enum):
    CPU_OCR = "cpu_ocr"
    LOCAL_CRITIC = "local_critic"
    GPU_VLM = "gpu_vlm"
    AGENT = "agent"


@dataclass(frozen=True)
class EngineSpec:
    engine_id: str
    version: str
    tier: EngineTier
    requires_gpu: bool = False
    enabled: bool = True


@dataclass(frozen=True)
class EngineRequest:
    source_sha: str
    page: int
    crop_box: tuple[int, int, int, int] | None
    dpi: int
    matrix: tuple[float, float, float, float, float, float] | None
    image: Any
    lang: str = "rus"
    profile: str = "prepared"
    address: dict[str, Any] | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class EngineResult:
    engine_id: str
    version: str
    status: str
    observations: tuple[dict[str, Any], ...] = ()
    confidence: float = 0.0
    gaps: tuple[str, ...] = ()
    elapsed_ms: int = 0


@runtime_checkable
class OcrEngine(Protocol):
    spec: EngineSpec

    def run(self, request: EngineRequest) -> EngineResult:
        ...


@runtime_checkable
class AgentAdapter(Protocol):
    def run_bundle(
        self,
        bundle: Any,
        *,
        targets: tuple[str, ...] = ("value",),
        response_mode: str = "targets",
    ) -> EngineResult:
        ...


class EngineRegistry:
    """Explicit registry preventing silent fallback to unregistered engines."""

    def __init__(self):
        self._engines: dict[str, OcrEngine] = {}

    def register(self, engine: OcrEngine, *, replace: bool = False) -> None:
        engine_id = engine.spec.engine_id
        if not engine_id:
            raise ValueError("empty engine_id")
        if engine_id in self._engines and not replace:
            raise ValueError(f"engine already registered: {engine_id}")
        self._engines[engine_id] = engine

    def unregister(self, engine_id: str) -> None:
        self._engines.pop(engine_id, None)

    def get(self, engine_id: str) -> OcrEngine | None:
        return self._engines.get(engine_id)

    def require(self, engine_id: str) -> OcrEngine:
        engine = self._engines.get(engine_id)
        if engine is None:
            raise KeyError(f"unregistered engine: {engine_id}")
        return engine

    def list_specs(self, tier: EngineTier | None = None) -> tuple[EngineSpec, ...]:
        specs = [e.spec for e in self._engines.values()]
        if tier is not None:
            specs = [s for s in specs if s.tier == tier]
        return tuple(sorted(specs, key=lambda s: s.engine_id))

    def available(self, tier: EngineTier | None = None, *, gpu_available: bool = False) -> tuple[EngineSpec, ...]:
        return tuple(
            s
            for s in self.list_specs(tier)
            if s.enabled and (not s.requires_gpu or gpu_available)
        )


class TesseractEngine:
    """Adapter wrapping the isolated Tesseract CPU worker."""

    def __init__(self, version: str = "best", *, enabled: bool = True):
        self.spec = EngineSpec("tesseract", version, EngineTier.CPU_OCR, requires_gpu=False, enabled=enabled)

    def run(self, request: EngineRequest) -> EngineResult:
        if not self.spec.enabled:
            return EngineResult(self.spec.engine_id, self.spec.version, "DISABLED", confidence=0.0, gaps=(f"{self.spec.engine_id}_disabled",))
        from adapters.ocr.engines import worker

        start = time.monotonic_ns()
        try:
            words = worker.tesseract(request.image, request.dpi, lang=request.lang)
        except Exception as exc:
            elapsed = (time.monotonic_ns() - start) // 1_000_000
            return EngineResult(
                self.spec.engine_id,
                self.spec.version,
                "ENGINE_UNAVAILABLE",
                gaps=(type(exc).__name__,),
                elapsed_ms=elapsed,
            )
        elapsed = (time.monotonic_ns() - start) // 1_000_000
        if not any(w.get("text", "").strip() for w in words):
            return EngineResult(
                self.spec.engine_id,
                self.spec.version,
                "OCR_EMPTY",
                observations=tuple(words),
                confidence=0.0,
                gaps=("ocr_empty",),
                elapsed_ms=elapsed,
            )
        confs = [float(w["confidence"]) / 100.0 for w in words if w.get("text", "").strip()]
        conf = max(0.0, min(1.0, sum(confs) / len(confs))) if confs else 0.0
        return EngineResult(
            self.spec.engine_id,
            self.spec.version,
            "OK",
            observations=tuple(words),
            confidence=round(conf, 4),
            elapsed_ms=elapsed,
        )


class PaddleEngine:
    """PP-OCRv6 FP32 CPU adapter (`OpenVINO FP32` / `ORT`) with conditional 2nd voice."""

    def __init__(self, version: str = "pp-ocrv6-fp32", *, runner=None, enabled: bool = True):
        self._runner = runner
        self.spec = EngineSpec("paddle", version, EngineTier.CPU_OCR, requires_gpu=False, enabled=enabled)

    def run(self, request: EngineRequest) -> EngineResult:
        if not self.spec.enabled:
            return EngineResult(self.spec.engine_id, self.spec.version, "DISABLED", confidence=0.0, gaps=(f"{self.spec.engine_id}_disabled",))
        from adapters.ocr.engines import worker

        start = time.monotonic_ns()
        try:
            words, _diag = worker.paddle(request.image, runner=self._runner)
        except Exception as exc:
            elapsed = (time.monotonic_ns() - start) // 1_000_000
            msg = str(exc)
            if msg in ("paddle_weights_unavailable", "paddle_runtime_unavailable", "paddle_session_loader_unconfigured"):
                reason = msg
            else:
                reason = type(exc).__name__
            return EngineResult(
                self.spec.engine_id,
                self.spec.version,
                "ENGINE_UNAVAILABLE",
                gaps=(reason,),
                elapsed_ms=elapsed,
            )
        elapsed = (time.monotonic_ns() - start) // 1_000_000
        if not words:
            return EngineResult(
                self.spec.engine_id,
                self.spec.version,
                "OCR_EMPTY",
                gaps=("ocr_empty",),
                elapsed_ms=elapsed,
            )
        confs = [float(w.get("confidence", 0.0)) for w in words]
        mean_conf = max(0.0, min(1.0, sum(confs) / len(confs)))
        return EngineResult(
            self.spec.engine_id,
            self.spec.version,
            "OK",
            observations=tuple(words),
            confidence=round(mean_conf, 4),
            elapsed_ms=elapsed,
        )


class MultiTaskCriticV2Engine:
    """Neural network #2 adapter: FP32 MultiTaskCellCriticV2 (RGB 48x192x3 + FiLM + 3 heads)."""

    def __init__(
        self,
        scorer=None,
        *,
        model=None,
        version: str = "multitask-critic-v2-fp32",
        precision: str = "fp32",
        profiled_int8: bool = False,
        enabled: bool = True,
    ):
        if precision.lower() == "int8" and not profiled_int8:
            raise ValueError("static_int8_forbidden_without_profile")
        self._scorer = scorer
        self._model = model
        self.precision = precision.lower()
        self.spec = EngineSpec("multitask_critic_v2", version, EngineTier.LOCAL_CRITIC, requires_gpu=False, enabled=enabled)

    def run(self, request: EngineRequest) -> EngineResult:
        if not self.spec.enabled:
            return EngineResult(self.spec.engine_id, self.spec.version, "DISABLED", confidence=0.0, gaps=(f"{self.spec.engine_id}_disabled",))
        if self._scorer is None and self._model is None:
            return EngineResult(
                self.spec.engine_id,
                self.spec.version,
                "ENGINE_UNAVAILABLE",
                confidence=0.0,
                gaps=("critic_model_unavailable",),
            )
        start = time.monotonic_ns()
        try:
            if self._model is not None:
                readings = request.metadata.get("readings") or {}
                texts = [str(r.get("text") or "") for r in readings.values() if isinstance(r, dict)]
                y1 = texts[0] if len(texts) >= 1 else ""
                y2 = texts[1] if len(texts) >= 2 else ""
                pred = self._model.predict(
                    request.image,
                    y1,
                    y2,
                    ctc_stats=request.metadata.get("ctc_stats"),
                    mixed_script=bool(request.metadata.get("mixed_script", False)),
                )
                raw = pred.to_observation_dict()
            else:
                raw = self._scorer(request)
                if isinstance(raw, EngineResult):
                    return raw
            score = float(raw["score"] if isinstance(raw, dict) else raw)
            if not math.isfinite(score):
                raise ValueError("non_finite_score")
            score = max(0.0, min(1.0, score))
            gaps = tuple(raw.get("gaps", ())) if isinstance(raw, dict) else ()
            obs = (dict(raw),) if isinstance(raw, dict) else ({"score": score},)
        except Exception as exc:
            elapsed = (time.monotonic_ns() - start) // 1_000_000
            return EngineResult(
                self.spec.engine_id,
                self.spec.version,
                "ENGINE_UNAVAILABLE",
                gaps=(type(exc).__name__,),
                elapsed_ms=elapsed,
            )
        elapsed = (time.monotonic_ns() - start) // 1_000_000
        return EngineResult(
            self.spec.engine_id,
            self.spec.version,
            "OK",
            observations=obs,
            confidence=round(score, 4),
            gaps=gaps,
            elapsed_ms=elapsed,
        )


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
        self._runner = runner
        self._gpu_available = gpu_available
        self.endpoint = endpoint
        self.timeout_s = timeout_s
        self.spec = EngineSpec("deepseek_ocr_2", version, EngineTier.GPU_VLM, requires_gpu=True, enabled=enabled)

    def _call_endpoint(self, request: EngineRequest) -> dict[str, Any]:
        import base64
        import io
        import json
        from urllib.parse import urlparse
        import urllib.request

        loopback = frozenset({"127.0.0.1", "::1", "localhost"})
        parsed = urlparse(self.endpoint or "")
        if (
            parsed.scheme != "http"
            or parsed.hostname not in loopback
            or parsed.username
            or parsed.password
        ):
            raise ValueError("unsafe_or_missing_endpoint")

        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None

        image_b64: str | None = None
        if request.image is not None and hasattr(request.image, "save"):
            buf = io.BytesIO()
            request.image.save(buf, format="PNG", dpi=(request.dpi, request.dpi))
            png = buf.getvalue()
            if len(png) > (2 << 20):
                raise ValueError("image_too_large")
            image_b64 = base64.b64encode(png).decode("ascii")

        body = json.dumps(
            dict(
                model=self.spec.version,
                source_sha=request.source_sha,
                page=request.page,
                crop_box=list(request.crop_box) if request.crop_box else None,
                dpi=request.dpi,
                address=request.address,
                image_b64=image_b64,
                max_retries=self.max_retries,
            )
        ).encode("utf-8")
        req = urllib.request.Request(
            self.endpoint,
            data=body,
            headers={"Content-Type": "application/json", "Accept-Encoding": "identity"},
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
        with opener.open(req, timeout=self.timeout_s) as resp:
            data = resp.read((1 << 20) + 1)
        if len(data) > (1 << 20):
            raise ValueError("response_too_large")
        return json.loads(data.decode("utf-8"))

    def run(self, request: EngineRequest) -> EngineResult:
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


def default_registry(
    *,
    gpu_available: bool = False,
    gpu_runner=None,
    gpu_endpoint: str | None = None,
    critic_scorer=None,
    critic_model=None,
    paddle_runner=None,
    paddleocr_vl_runner=None,
    paddleocr_vl_endpoint: str | None = None,
) -> EngineRegistry:
    from adapters.ocr.engines.vlm_gpu import VlmGpuEngine

    registry = EngineRegistry()
    registry.register(TesseractEngine())
    registry.register(PaddleEngine(runner=paddle_runner))
    if critic_scorer is not None or critic_model is not None:
        registry.register(MultiTaskCriticV2Engine(scorer=critic_scorer, model=critic_model))
    registry.register(
        VlmGpuEngine(
            runner=paddleocr_vl_runner,
            gpu_available=gpu_available,
            endpoint=paddleocr_vl_endpoint,
            engine_id="paddleocr_vl",
            model="PaddlePaddle/PaddleOCR-VL-1.8",
            role="l3a_structural",
        )
    )
    registry.register(
        VlmGpuEngine(
            runner=gpu_runner,
            gpu_available=gpu_available,
            endpoint=gpu_endpoint,
            engine_id="vlm_gpu",
            model="Qwen/Qwen3-VL-8B-Instruct",
            role="l3b_arbiter",
        )
    )
    return registry


from adapters.ocr.engines.vlm_gpu import (  # noqa: E402
    VlmGpuConfig,
    VlmGpuEngine,
    detect_ngram_repetition,
    dynamic_max_tokens,
    is_forbidden_thinking_model,
)

__all__ = [
    "AgentAdapter",
    "DeepSeekGpuEngine",
    "EngineRegistry",
    "EngineRequest",
    "EngineResult",
    "EngineSpec",
    "EngineTier",
    "MultiTaskCriticV2Engine",
    "OcrEngine",
    "PaddleEngine",
    "TesseractEngine",
    "VlmGpuConfig",
    "VlmGpuEngine",
    "default_registry",
    "detect_ngram_repetition",
    "dynamic_max_tokens",
    "is_forbidden_thinking_model",
    "parse_vlm_response",
]
