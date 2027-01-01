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

    def test_tiled_page_preserves_the_original_plan(self) -> None:
        plan = self.plan(width=5300)
        self.assertEqual(plan.mode, "tiled")
        self.assertEqual(plan.dpi, compute_smart_dpi())
