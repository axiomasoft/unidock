"""Pluggable table-channel detector protocol and registry (Channels A/B/C + borderless)."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from PIL import Image

from adapters.ocr.detection.borderless import detect_borderless_grid
from adapters.ocr.detection.channels.cv_lines import (
    CV_MAX_COLS,
    CV_MAX_ROWS,
    extract_cv_lines,
)
from adapters.ocr.detection.channels.vector_channel import normalize_channel_a_segments
from adapters.ocr.detection.config import CvLinePolicy
from adapters.ocr.detection.tsr_tatr import TsrOnnxRuntime, run_tatr_striped


@dataclass(frozen=True)
class ChannelDetectionInput:
    """Immutable inputs shared across pluggable table-channel detectors."""

    image: Image.Image | None
    tokens: Sequence[Any]
    operators: dict[str, Any] | None
    dpi: int
    table_box: tuple[float, float, float, float]
    curved: bool = False
    pdf_to_px: Callable[[float, float], tuple[float, float]] | None = None
    crop_box: Sequence[float] | None = None
    row_bounds: tuple[tuple[float, float], ...] = ()
    tsr_runtime: TsrOnnxRuntime | None = None
    tsr_runner: Callable[..., dict[str, Any]] | None = None
    cv_policy: CvLinePolicy = CvLinePolicy()


@dataclass(frozen=True)
class ChannelEvidence:
    """Normalized evidence produced by one ChannelDetector plugin."""

    channel: str
    status: str
    x_axes: tuple[float, ...] = ()
    y_axes: tuple[float, ...] = ()
    h_probs: tuple[tuple[float, ...], ...] = ()
    v_probs: tuple[tuple[float, ...], ...] = ()
    segments: tuple[Any, ...] = ()
    meta: dict[str, Any] = field(default_factory=dict)
    gap: str | None = None


class ChannelDetector(Protocol):
    name: str

    def detect(self, inp: ChannelDetectionInput) -> ChannelEvidence: ...


class VectorChannelDetector:
    """Channel A: PDF native vector line segments."""

    name = "vector"

    def detect(self, inp: ChannelDetectionInput) -> ChannelEvidence:
        ch_a = normalize_channel_a_segments(inp.operators, pdf_to_px=inp.pdf_to_px, dpi=inp.dpi, crop_box=inp.crop_box)
        return ChannelEvidence(
            channel=self.name,
            status=ch_a.status,
            x_axes=ch_a.x_axes_px,
            y_axes=ch_a.y_axes_px,
            segments=ch_a.segments,
            meta={"segments_used": len(ch_a.segments)},
        )


class CvMorphLineDetector:
    """Channel B: stamp-suppressed morphological CV line detector."""

    name = "cv_lsd"

    def detect(self, inp: ChannelDetectionInput) -> ChannelEvidence:
        if inp.image is None:
            return ChannelEvidence(
                channel=self.name,
                status="skipped",
                meta={"segments_used": 0, "branch_b_stamp_suppressed": False},
            )
        ch_b = extract_cv_lines(
            inp.image,
            tokens=inp.tokens,
            dpi=inp.dpi,
            max_cols=CV_MAX_COLS,
            max_rows=CV_MAX_ROWS,
            policy=inp.cv_policy,
        )
        status = "ok" if len(ch_b.x_axes) >= 2 and len(ch_b.y_axes) >= 2 else "unobserved"
        return ChannelEvidence(
            channel=self.name,
            status=status,
            x_axes=ch_b.x_axes,
            y_axes=ch_b.y_axes,
            h_probs=ch_b.h_probs,
            v_probs=ch_b.v_probs,
            segments=ch_b.segments,
            meta={
                "segments_used": len(ch_b.segments),
                "branch_b_stamp_suppressed": bool(ch_b.branch_b_summary.get("stamp_suppressed", False)),
                "cv_evidence": ch_b,
            },
        )


class NeuralTsrDetector:
    """Channel C: optional TATR-v1.1-All / LORE neural table structure detector."""

    name = "tsr_onnx"

    def detect(self, inp: ChannelDetectionInput) -> ChannelEvidence:
        default_id = "lore" if inp.curved else "tatr_v1_1_all"
        if inp.tsr_runtime is None and inp.tsr_runner is None:
            return ChannelEvidence(
                channel=self.name,
                status="skipped",
                meta={"model_id": default_id, "tiled_strips": 0},
            )
        ch_c = run_tatr_striped(
            inp.tsr_runtime or TsrOnnxRuntime(),
            inp.image,
            inp.table_box,
            inp.row_bounds,
            curved=inp.curved,
            runner=inp.tsr_runner,
        )
        return ChannelEvidence(
            channel=self.name,
            status=ch_c.status,
            x_axes=ch_c.x_axes,
            y_axes=ch_c.y_axes,
            h_probs=ch_c.h_probs,
            v_probs=ch_c.v_probs,
            meta={"model_id": ch_c.model_id, "tiled_strips": ch_c.tiled_strips},
            gap=ch_c.gap,
        )


class BorderlessWhitespaceDetector:
    """Borderless channel: Docstrum + banner masking + Breuel rivers + MAD test."""

    name = "borderless"

    def detect(self, inp: ChannelDetectionInput) -> ChannelEvidence:
        bl = detect_borderless_grid(inp.tokens, inp.table_box)
        return ChannelEvidence(
            channel=self.name,
            status=bl.status,
            x_axes=bl.x_axes if bl.status == "ok" else (),
            y_axes=bl.y_axes if bl.status == "ok" else (),
            h_probs=bl.h_probs if bl.status == "ok" else (),
            v_probs=bl.v_probs if bl.status == "ok" else (),
            meta={"rivers_count": len(bl.rivers), "passed_alignment_test": bool(bl.passed_alignment_test)},
        )


class ChannelDetectorRegistry:
    """Explicit registry of table detection channels (no hardcoded inline ladders)."""

    def __init__(self, detectors: Sequence[ChannelDetector] = ()) -> None:
        self._detectors: dict[str, ChannelDetector] = {}
        for det in detectors:
            self.register(det)

    def register(self, detector: ChannelDetector) -> None:
        self._detectors[detector.name] = detector

    def get(self, name: str) -> ChannelDetector:
        return self._detectors[name]

    def names(self) -> tuple[str, ...]:
        return tuple(self._detectors.keys())


def default_channel_registry() -> ChannelDetectorRegistry:
    return ChannelDetectorRegistry(
        (
            VectorChannelDetector(),
            CvMorphLineDetector(),
            NeuralTsrDetector(),
            BorderlessWhitespaceDetector(),
        )
    )


__all__ = [
    "BorderlessWhitespaceDetector",
    "ChannelDetectionInput",
    "ChannelDetector",
    "ChannelDetectorRegistry",
    "ChannelEvidence",
    "CvMorphLineDetector",
    "NeuralTsrDetector",
    "VectorChannelDetector",
    "default_channel_registry",
]
