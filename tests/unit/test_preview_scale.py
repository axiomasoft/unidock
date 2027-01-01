"""Regression tests for the scale used to prepare a PDF page, before any OCR."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw

from adapters.ocr.geometry.tiling import MIN_SMART_DPI, SmartDpiPlan, compute_smart_dpi
from adapters.ocr.service import page_prep


class PreviewScaleTests(unittest.TestCase):
    def plan(
        self,
        *,
        dpi: int = 150,
        heights: tuple[int, ...] = (24, 24, 24, 24, 24),
        second_row: str = "",
        shift: int = 0,
        native: str = "",
        mode: str = "prepared",
        rotation: int = 0,
        width: int = 360,
        wrong_scale: bool = False,
        structural=None,
    ) -> SmartDpiPlan:
        def px(points: int) -> int:
            return points * dpi // 72

        thumb = Image.new("RGB", (px(width), px(120)), "white")
        draw = ImageDraw.Draw(thumb)
        for index, height in enumerate(heights):
            x = px(10 + 20 * index)
            baseline = 50 + (shift if index == 0 else 0)
            draw.rectangle((x, px(baseline - height), x + px(12), px(baseline)), fill="black")
            if second_row:
                draw.rectangle((x, px(70), x + px(12), px(94)), fill=second_row)
        meta = {
            "geometry": {"crop": [0, 0, width + (30 if wrong_scale else 0), 120], "rotate": rotation},
            "native": {"visible": "", "hidden": native, "glyph_count": len(native)},
            "raster": [],
        }
        if structural:
            meta.update(structural)
        preview = None if dpi == 150 else (meta, thumb)
        with (
            patch.object(page_prep.worker, "render", return_value=(meta, thumb)),
            patch.object(page_prep, "_acquire_source_raster", return_value=(None, 0, None, {})) as acquire,
        ):
            page_prep.prepare_page_raster("synthetic.pdf", 1, mode, preview=preview)
        return acquire.call_args.args[3]

    def test_isolated_large_line_uses_smart_dpi_floor_for_both_preview_paths(self) -> None:
        for dpi in (72, 150):
            with self.subTest(dpi=dpi):
                plan = self.plan(dpi=dpi)
                self.assertEqual(plan.dpi, MIN_SMART_DPI)
                self.assertEqual(plan.width_px, 360 * MIN_SMART_DPI // 72)
                self.assertEqual(plan.height_px, 120 * MIN_SMART_DPI // 72)

    def test_ambiguous_or_small_text_keeps_standard_plan(self) -> None:
        for dpi in (72, 150):
            for case in (
                {"heights": (8, 8, 8, 8)},
                {"heights": (24, 24, 12, 24)},
                {"heights": (24,)},
                {"second_row": "black"},
                {"second_row": "darkgray"},
                {"shift": 6},
                {"native": "hidden"},
                {"mode": "ocr"},
                {"rotation": 180},
                {"wrong_scale": True},
            ):
                with self.subTest(dpi=dpi, case=case):
                    self.assertEqual(self.plan(dpi=dpi, **case).dpi, compute_smart_dpi())

    def test_only_clean_full_page_structural_scans_can_use_reduced_dpi(self):
        for dpi in (72, 150):
            self.assertEqual(self.plan(dpi=dpi, structural=scan_metadata()).dpi, MIN_SMART_DPI)
            for meta in (
                scan_metadata(width=300),
                scan_metadata(gaps=["image_placement_unresolved"]),
                scan_metadata(form_ops=1),
                scan_metadata(clip_ops=1),
                scan_metadata(vector_ops=1),
                scan_metadata(text_ops=1),
                scan_metadata(image_ops=True),
                scan_metadata(image_ops=2),
                scan_metadata(image_placements=[]),
                scan_metadata(hidden_oc_ops=1),
                scan_metadata(invisible_text_ops=1),
                scan_metadata(channel_a_status="limit"),
                dict(scan_metadata(), jbig2_lossy_substitution_risk=True),
                dict(scan_metadata(), operator_gap="limit"),
                dict(scan_metadata(), raster=[]),
                dict(scan_metadata(), operators={}),
            ):
                with self.subTest(dpi=dpi, meta=meta):
                    self.assertEqual(self.plan(dpi=dpi, structural=meta).dpi, compute_smart_dpi())

    def test_tiled_page_preserves_the_original_plan(self) -> None:
        plan = self.plan(width=5300)
        self.assertEqual(plan.mode, "tiled")
        self.assertEqual(plan.dpi, compute_smart_dpi())


def structural_operators(**overrides):
    return {
        "channel_a_status": "ok",
        "channel_a_segments": [],
        "clip_ops": 0,
        "clip_text_ops": 0,
        "clipped_text_ops": 0,
        "form_ops": 0,
        "hidden_oc_ops": 0,
        "hidden_oc_text_ops": 0,
        "invisible_text_ops": 0,
        "low_contrast_text_ops": 0,
        "xobj_invocations": 0,
        "text_ops": 0,
        "vector_only": False,
        "vector_ops": 0,
        "image_ops": 0,
        "image_placements": [],
        **overrides,
    }


def scan_metadata(*, width=360, **overrides):
    from adapters.ocr.service.image_placements import attach_raster

    hit = dict(object=[4, 0], ordinal=1, width=750, height=250, ctm=[width, 0, 0, 120, 0, 0])
    ops = structural_operators(image_ops=1, image_placements=[hit])
    ops.update(overrides)
    meta = dict(geometry={"crop": [0, 0, 360, 120], "rotate": 0, "unit": 1}, operators=ops)
    attach_raster(meta, meta, [])
    return meta
