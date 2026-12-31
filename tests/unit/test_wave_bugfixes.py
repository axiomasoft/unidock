"""Regression tests for bugs discovered on hard-visual-wave-20261229."""

from __future__ import annotations

import unittest
from decimal import Decimal

from PIL import Image

from adapters.extensions.structural import column_type_signature, discover_arithmetic_triples
from adapters.ocr.assembly.photo_gate import is_non_document_photo
from adapters.ocr.engines.worker import TESSERACT_MAX_PIXELS, _fit_tesseract_image


class TestWaveBugfixes(unittest.TestCase):
    def test_structural_guards_decimal_overflow_and_preserves_valid_triples(self) -> None:
        huge_ocr_noise = "9" * 35
        rows = [
            (0, {0: "1", 1: huge_ocr_noise, 2: "100", 3: "2", 4: "50", 5: "100"}),
            (1, {0: "2", 1: "1e40", 2: "200", 3: "3", 4: "20", 5: "60"}),
            (2, {0: "3", 1: "NaN", 2: "Infinity", 3: "4", 4: "10", 5: "40"}),
        ]
        triples = discover_arithmetic_triples(rows, tolerance=Decimal("0.01"))
        self.assertTrue(any(t[:3] == (3, 4, 5) and t[3] == 1.0 for t in triples))

        table = {
            "cols": 4,
            "cells": [
                {"row": 0, "col": 0, "text": huge_ocr_noise},
                {"row": 0, "col": 1, "text": "1e40"},
                {"row": 0, "col": 2, "text": "NaN"},
                {"row": 0, "col": 3, "text": "42"},
            ],
        }
        sig = column_type_signature(table)
        self.assertEqual(len(sig), 4)
        self.assertEqual(sig[3], "index")

    def test_fit_tesseract_image_bounds_high_mp_without_touching_normal_scans(self) -> None:
        normal = Image.new("RGB", (2480, 3508), (255, 255, 255))
        work_im, eff_dpi, scale = _fit_tesseract_image(normal, 300)
        self.assertEqual(scale, 1.0)
        self.assertEqual(eff_dpi, 300)
        self.assertEqual(work_im.size, (2480, 3508))

        huge = Image.new("RGB", (4284, 5712), (240, 240, 240))
        work_huge, eff_dpi_huge, scale_huge = _fit_tesseract_image(huge, 150)
        self.assertLess(scale_huge, 1.0)
        self.assertLessEqual(work_huge.width * work_huge.height, TESSERACT_MAX_PIXELS)
        self.assertGreaterEqual(eff_dpi_huge, 72)

    def test_photo_gate_tinted_paper_and_strong_text_override(self) -> None:
        cream_form = Image.new("RGB", (400, 300), (253, 249, 216))
        self.assertFalse(is_non_document_photo(cream_form, []))

        dim_map = Image.new("RGB", (400, 300), (90, 95, 85))
        strong_words = [
            {"text": w, "confidence": 82.0}
            for w in ("Схема", "улица", "проезд", "участок", "переулок", "Северная")
        ] + [{"text": "noise", "confidence": 10.0}] * 15
        self.assertFalse(is_non_document_photo(dim_map, strong_words))

        dark_photo = Image.new("RGB", (400, 300), (40, 20, 60))
        weak_words = [{"text": "абв", "confidence": 20.0}] * 20
        self.assertTrue(is_non_document_photo(dark_photo, weak_words))


if __name__ == "__main__":
    unittest.main()
