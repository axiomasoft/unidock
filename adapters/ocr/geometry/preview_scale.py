"""Conservative cap-height evidence for Smart DPI from an already-rendered preview."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum, auto
from typing import Any, Protocol

from adapters.ocr.geometry.tiling import (
    MIN_SMART_DPI,
    SINGLE_PASS_MAX_PIXELS,
    TARGET_CAP_HEIGHT_PX,
    SmartDpiPlan,
    plan_smart_dpi_and_tiling,
)


class ScaleSource(Enum):
    RENDER_ONLY = auto()
    FULL_PAGE_SCAN = auto()
    TEXT = auto()
    QUARANTINED = auto()


_ZERO_COUNTERS = frozenset(
    {
        "clip_ops",
        "clip_text_ops",
        "clipped_text_ops",
        "form_ops",
        "hidden_oc_ops",
        "hidden_oc_text_ops",
        "low_contrast_text_ops",
        "vector_ops",
        "xobj_invocations",
    }
)
_COUNTS = frozenset({"text_ops", "image_ops", "invisible_text_ops"})
_SUPPORTED = (
    _ZERO_COUNTERS
    | _COUNTS
    | {
        "channel_a_status",
        "channel_a_segments",
        "vector_only",
        "image_placements",
        "smart_dpi_plan",
        "gaps",
        "tr3_class",
    }
)


def _full_page_scan(meta: Mapping[str, Any], placements: Any) -> bool:
    """Require the reader's single invocation and a matching verified placement."""
    raster = meta.get("raster")
    if not isinstance(raster, list) or len(raster) != 1 or not isinstance(placements, list) or len(placements) != 1:
        return False
    hit, placed = placements[0], raster[0]
    if not isinstance(hit, dict) or not isinstance(placed, dict) or not placed.get("structural"):
        return False
    crop = meta["geometry"]["crop"]
    return (
        crop[:2] == [0, 0]
        and hit.get("ctm") == [crop[2], 0, 0, crop[3], 0, 0]
        and hit.get("ordinal") == placed.get("ordinal") == 1
        and placed.get("info") == {"width": hit.get("width"), "height": hit.get("height")}
        and isinstance(hit.get("object"), list)
        and placed.get("placement") == {"image": " ".join(map(str, hit["object"]))}
    )


def scale_source(meta: Mapping[str, Any]) -> ScaleSource | None:
    """Select the eligible raster checks. Never infer visibility from an operator summary."""
    if (
        meta.get("annotations")
        or "operator_gap" in meta
        or meta.get("jbig2_lossy_substitution_risk", False) is not False
        or meta.get("page_metadata_incomplete", False) is not False
    ):
        return None
    ops = meta.get("operators", [])
    if ops == [] and not meta.get("raster"):
        return ScaleSource.RENDER_ONLY
    if (
        not isinstance(ops, dict)
        or not ops.keys() <= _SUPPORTED
        or ops.get("channel_a_status") != "ok"
        or ops.get("channel_a_segments") != []
        or ops.get("vector_only") is not False
        or ops.get("gaps", []) != []
        or any(type(ops.get(k)) is not int or ops[k] != 0 for k in _ZERO_COUNTERS)
        or any(type(ops.get(k)) is not int or ops[k] < 0 for k in _COUNTS)
    ):
        return None
    images, text, invisible = ops["image_ops"], ops["text_ops"], ops["invisible_text_ops"]
    placements = ops.get("image_placements")
    native = meta["native"]
    if images:
        if (
            images == 1
            and text == invisible == 0
            and "tr3_class" not in ops
            and not native.get("glyph_count")
            and not native.get("visible")
            and not native.get("hidden")
            and _full_page_scan(meta, placements)
        ):
            return ScaleSource.FULL_PAGE_SCAN
        return None
    if placements != [] or meta.get("raster"):
        return None
    if invisible == 0 and text and "tr3_class" not in ops and native.get("visible") and not native.get("hidden"):
        return ScaleSource.TEXT
    # A single painted text operation can be checked in pixels only. The guard
    # must already have quarantined all strings, including the painted one.
    if (
        invisible
        and text - invisible == 1
        and ops.get("tr3_class") == "hidden_text_injection"
        and native.get("visible") == ""
    ):
        return ScaleSource.QUARANTINED
    return None


@dataclass(frozen=True)
class HeightEvidence:
    verified: bool
    cap_height_pt: float | None = None


class HeightProbe(Protocol):
    def measure(self, image: Any, dpi: int) -> HeightEvidence: ...


@dataclass(frozen=True)
class IsolatedLinePolicy:
    # Use high-contrast ink for measurement. If the wider contrast range
    # reveals additional content outside the line, keep the default plan.
    dark_below: int = 128
    faint_below: int = 192
    min_marks: int = 3
    # Each edge can be displaced by one pixel when rasterizing a preview.
    edge_error_px: int = 1


@dataclass(frozen=True)
class IsolatedLineProbe:
    """Verify a single horizontal band of aligned marks without interpreting their text."""

    policy: IsolatedLinePolicy = IsolatedLinePolicy()

    def measure(self, image: Any, dpi: int) -> HeightEvidence:
        unknown = HeightEvidence(False)
        if dpi <= 0 or image.width * image.height > SINGLE_PASS_MAX_PIXELS:
            return unknown
        luma = image.convert("L")
        mask = luma.point(lambda value: 255 if value < self.policy.dark_below else 0)
        bounds = mask.getbbox()
        if bounds is None or min(bounds[0], bounds[1], image.width - bounds[2], image.height - bounds[3]) <= 0:
            return unknown
        faint = luma.point(lambda value: 255 if value < self.policy.faint_below else 0).getbbox()
        if faint is None or any(abs(a - b) > self.policy.edge_error_px for a, b in zip(bounds, faint, strict=True)):
            return unknown
        band = mask.crop(bounds)
        columns, rows = band.getprojection()
        if not all(rows):
            return unknown

        min_height = band.height
        count = 0
        start = None
        tolerance = self.policy.edge_error_px * 2
        for x, occupied in enumerate([*columns, 0]):
            if occupied and start is None:
                start = x
            if occupied or start is None:
                continue
            mark = band.crop((start, 0, x, band.height))
            start = None
            box = mark.getbbox()
            if box is None or box[1] > tolerance or band.height - box[3] > tolerance:
                return unknown
            height = box[3] - box[1]
            if mark.width > height or not all(mark.getprojection()[1][box[1] : box[3]]):
                return unknown
            min_height = min(min_height, height)
            count += 1
        # Even the shortest mark, allowing for edge quantization, must already
        # meet the existing Smart DPI target at the lowest permitted scale.
        lower_bound = min_height - tolerance
        if count < self.policy.min_marks or lower_bound * MIN_SMART_DPI < TARGET_CAP_HEIGHT_PX * dpi:
            return unknown
        return HeightEvidence(True, lower_bound * 72 / dpi)


_DEFAULT_PROBE = IsolatedLineProbe()


def plan_preview(
    mode: str,
    meta: Mapping[str, Any],
    thumb: Any,
    preview_dpi: int,
    width_pt: float,
    height_pt: float,
    user_unit: float,
    *,
    probe: HeightProbe = _DEFAULT_PROBE,
) -> SmartDpiPlan:
    """Keep normal tiling, budgets and DPI unless a large isolated line is verified."""
    plan = plan_smart_dpi_and_tiling(width_pt, height_pt, user_unit=user_unit)
    native = meta.get("native") or {}
    if (
        mode != "prepared"
        or plan.mode != "single_pass"
        or meta["geometry"].get("rotate")
        or native.get("glyph_count")
        or native.get("visible")
        or native.get("hidden")
        or scale_source(meta) not in (ScaleSource.RENDER_ONLY, ScaleSource.FULL_PAGE_SCAN)
    ):
        return plan
    # The renderer rounds each dimension to whole pixels.
    if any(
        abs(size * user_unit * preview_dpi / 72 - px) > 1
        for size, px in zip((width_pt, height_pt), thumb.size, strict=True)
    ):
        return plan
    evidence = probe.measure(thumb, preview_dpi)
    if not evidence.verified or evidence.cap_height_pt is None:
        return plan
    candidate = plan_smart_dpi_and_tiling(
        width_pt, height_pt, user_unit=user_unit, cap_height_pt=evidence.cap_height_pt
    )
    return candidate if candidate.dpi == MIN_SMART_DPI else plan
