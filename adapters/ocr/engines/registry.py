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
                priority = ("cell_symbol", "cell_line", "cell_block", "eslav", "paddle", "prepared")
                same_tier: list[str] = []
                for pk in priority:
                    rv = readings.get(pk)
                    if isinstance(rv, dict) and str(rv.get("text") or "").strip():
                        same_tier.append(str(rv["text"]).strip())
                for rk, rv in readings.items():
                    if rk in priority or rk == "ocr":
                        continue
                    if isinstance(rv, dict) and str(rv.get("text") or "").strip():
                        same_tier.append(str(rv["text"]).strip())
                if not same_tier and isinstance(readings.get("ocr"), dict):
                    ot = str(readings["ocr"].get("text") or "").strip()
                    if ot:
                        same_tier.append(ot)
                y1 = same_tier[0] if len(same_tier) >= 1 else ""
                y2 = same_tier[1] if len(same_tier) >= 2 else ""
                ctc_stats = request.metadata.get("ctc_stats")
                if ctc_stats is None:
                    w_raw = request.metadata.get("word_confidences") or ()
                    w_norm = [max(0.0, min(1.0, float(c) / 100.0 if float(c) > 1.0 else float(c))) for c in w_raw]
                    if w_norm:
                        w_min, w_mean = min(w_norm), sum(w_norm) / len(w_norm)
                        p = max(1e-4, min(1.0 - 1e-4, w_mean))
                        ent = -(p * math.log(p) + (1.0 - p) * math.log(1.0 - p)) * 2.0
                        ctc_stats = {
                            "min_margin": round(max(0.0, min(1.0, 2.0 * w_min - 1.0)), 4),
                            "mean_margin": round(max(0.0, min(1.0, 2.0 * w_mean - 1.0)), 4),
                            "mean_entropy": round(ent, 4),
                            "mean_confidence": round(w_mean, 4),
                        }
                pred = self._model.predict(
                    request.image,
                    y1,
                    y2,
                    ctc_stats=ctc_stats,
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


from adapters.ocr.engines.vlm_deepseek import DeepSeekGpuEngine, parse_vlm_response  # noqa: E402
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
