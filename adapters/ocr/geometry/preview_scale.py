"""Conservative cap-height evidence for Smart DPI from an already-rendered preview."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from adapters.ocr.geometry.tiling import (
    MIN_SMART_DPI,
    SINGLE_PASS_MAX_PIXELS,
    TARGET_CAP_HEIGHT_PX,
    SmartDpiPlan,
    plan_smart_dpi_and_tiling,
)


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
        or len(meta.get("raster") or ()) > 1
        or meta.get("operators")
        or meta.get("annotations")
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
