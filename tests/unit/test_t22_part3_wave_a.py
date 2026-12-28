"""Neutral unit tests for T22 Part 3 Wave A OCR improvements."""

from __future__ import annotations

import unittest
from dataclasses import dataclass
from types import SimpleNamespace

from PIL import Image, ImageDraw

from adapters.ocr.arbitration.config import ColumnCasePolicy
from adapters.ocr.arbitration.reading_arbiter import ReadingArbiter, reconcile_column_base_case
from adapters.ocr.arbitration.triggers import (
    NumericColumnSingleCharTrigger,
    TriggerContext,
    detect_numeric_columns,
)
from adapters.ocr.assembly.page_blocks_geom import _assign_block_role, _group_ocr_lines
from adapters.ocr.detection.config import CellTokenNoisePolicy
from adapters.ocr.detection.horizontal_ruled import detect_horizontal_ruled_table
from adapters.ocr.detection.ruled import filter_cell_micro_specks
from adapters.ocr.geometry.config import SkewPolicy
from adapters.ocr.geometry.skew import estimate_skew
from adapters.ocr.geometry.tiling import stitch_tiled_lines
from adapters.ocr.service.sparse_fallback import SparsePageFallbackPolicy, _tighten_box_to_ink


@dataclass(frozen=True)
class _Seg:
    orientation: str
    x0: float
    y0: float
    x1: float
    y1: float


class TestWaveAColumnAndNoise(unittest.TestCase):
    def test_reconcile_column_base_case_positive_and_negative(self) -> None:
        cells = [
            {"rows": [0, 1], "columns": [5, 6], "readings": {"prepared": {"words": [1], "text": "Ед."}}},
            {"rows": [1, 2], "columns": [5, 6], "readings": {"prepared": {"words": [2], "text": "м²"}}},
            {"rows": [2, 3], "columns": [5, 6], "readings": {"prepared": {"words": [3], "text": "м³"}}},
            {"rows": [3, 4], "columns": [5, 6], "readings": {"prepared": {"words": [4], "text": "м²"}}},
            {"rows": [4, 5], "columns": [5, 6], "readings": {"prepared": {"words": [5], "text": "м³"}}},
            {"rows": [5, 6], "columns": [5, 6], "readings": {"prepared": {"words": [6], "text": "М"}}},
        ]
        updated = reconcile_column_base_case(
            cells, policy=ColumnCasePolicy(min_matching_siblings=4, min_sibling_ratio=0.60)
        )
        self.assertEqual(updated, 1)
        arb = ReadingArbiter().arbitrate(cells[5])
        self.assertEqual(arb.text, "м")
        self.assertTrue(arb.receipt is not None and arb.receipt.verified)
        self.assertEqual(arb.receipt.verifier, "column_base_case_consensus")

        # Negative: different base letter must NOT be modified.
        other = [
            {"rows": [1, 2], "columns": [5, 6], "readings": {"prepared": {"words": [1], "text": "м²"}}},
            {"rows": [2, 3], "columns": [5, 6], "readings": {"prepared": {"words": [2], "text": "м³"}}},
            {"rows": [3, 4], "columns": [5, 6], "readings": {"prepared": {"words": [3], "text": "м²"}}},
            {"rows": [4, 5], "columns": [5, 6], "readings": {"prepared": {"words": [4], "text": "м³"}}},
            {"rows": [5, 6], "columns": [5, 6], "readings": {"prepared": {"words": [5], "text": "К"}}},
        ]
        self.assertEqual(reconcile_column_base_case(other), 0)
        self.assertEqual(ReadingArbiter().arbitrate(other[4]).text, "К")

        # Negative: fewer than min_matching_siblings.
        few = cells[1:4] + [cells[5].copy()]
        few[3] = {"rows": [5, 6], "columns": [5, 6], "readings": {"prepared": {"words": [6], "text": "М"}}}
        self.assertEqual(reconcile_column_base_case(few), 0)

    def test_numeric_column_single_char_trigger(self) -> None:
        cells = [
            {"rows": [1, 2], "columns": [0, 1], "readings": {"prepared": {"text": "1"}}},
            {"rows": [2, 3], "columns": [0, 1], "readings": {"prepared": {"text": "2"}}},
            {"rows": [3, 4], "columns": [0, 1], "readings": {"prepared": {"text": "З"}}},
            {"rows": [4, 5], "columns": [0, 1], "readings": {"prepared": {"text": "4"}}},
            {"rows": [1, 2], "columns": [1, 2], "readings": {"prepared": {"text": "Alpha"}}},
            {"rows": [2, 3], "columns": [1, 2], "readings": {"prepared": {"text": "Beta"}}},
            {"rows": [3, 4], "columns": [1, 2], "readings": {"prepared": {"text": "В"}}},
        ]
        num_cols = detect_numeric_columns(cells)
        self.assertIn(0, num_cols)
        self.assertNotIn(1, num_cols)
        trig = NumericColumnSingleCharTrigger()
        im = Image.new("L", (40, 40), 255)
        self.assertEqual(
            trig.evaluate(TriggerContext(im, cells[2], (0, 0, 20, 20), ("З",), is_numeric_col=True), None), 0
        )  # type: ignore[arg-type]
        self.assertIsNone(
            trig.evaluate(TriggerContext(im, cells[6], (0, 0, 20, 20), ("В",), is_numeric_col=False), None)
        )  # type: ignore[arg-type]

    def test_filter_cell_micro_specks(self) -> None:
        hits = [(i, (i * 40.0, 100.0, i * 40.0 + 30.0, 126.0), f"word{i}") for i in range(8)] + [
            (9, (10.0, 105.0, 18.0, 110.0), "В"),
            (10, (50.0, 112.0, 62.0, 115.0), "-"),
            (11, (70.0, 120.0, 74.0, 124.0), ","),
        ]
        kept = filter_cell_micro_specks(hits, policy=CellTokenNoisePolicy())
        texts = [t for _, _, t in kept]
        self.assertNotIn("В", texts)
        self.assertIn("-", texts)
        self.assertIn(",", texts)
        self.assertIn("word0", texts)


class TestWaveASkewSparseAndBlocks(unittest.TestCase):
    def test_sparse_skew_guard_zeroes_tiny_digit_page(self) -> None:
        im = Image.new("L", (800, 1000), 255)
        draw = ImageDraw.Draw(im)
        for x, y, ch in ((120, 150, "2"), (420, 150, "2"), (540, 150, "26"), (660, 150, "52")):
            draw.text((x, y), ch, fill=10)
        est = estimate_skew(im, policy=SkewPolicy())
        self.assertEqual(est.angle_deg, 0.0)

    def test_tighten_box_to_ink(self) -> None:
        im = Image.new("L", (200, 200), 255)
        draw = ImageDraw.Draw(im)
        draw.rectangle((40, 60, 70, 90), fill=20)
        tight = _tighten_box_to_ink(im, (20, 30, 110, 120), SparsePageFallbackPolicy())
        self.assertGreaterEqual(tight[0], 35)
        self.assertGreaterEqual(tight[1], 55)
        self.assertLessEqual(tight[2], 75)
        self.assertLessEqual(tight[3], 95)

    def test_group_ocr_lines_splits_wide_to_narrow_and_isolates_caption(self) -> None:
        # Wide tabular row followed by short indented summary total.
        row_items = [
            ("2 2 3 200 600", [40000.0, 71000.0, 543000.0, 80000.0]),
            ("1200", [84000.0, 91000.0, 111000.0, 100000.0]),
        ]
        groups = _group_ocr_lines(row_items, w_mpt=595000.0)
        self.assertEqual(len(groups), 2)

        # Small centered caption must not merge into surrounding body lines.
        cap_items = [
            ("Line one of main body paragraph text here", [100000.0, 300000.0, 480000.0, 309000.0]),
            ("(small centered caption)", [250000.0, 315000.0, 380000.0, 321000.0]),
            ("Line two of next body paragraph text here", [100000.0, 327000.0, 480000.0, 336000.0]),
        ]
        cap_groups = _group_ocr_lines(cap_items, w_mpt=600000.0)
        self.assertEqual(len(cap_groups), 3)
        self.assertEqual(
            _assign_block_role(
                [250000.0, 315000.0, 380000.0, 321000.0],
                "(small centered caption)",
                w_mpt=600000.0,
                h_mpt=800000.0,
                h_med=9000.0,
            ),
            "footnote",
        )

        # Short centered wrapped word close to subtitle above must NOT split as a caption.
        wrap_items = [
            ("Centered long document title line", [74000.0, 121000.0, 532000.0, 130000.0]),
            ("Continuation of centered subtitle", [74000.0, 135000.0, 532000.0, 144000.0]),
            ("область", [290000.0, 147000.0, 317000.0, 153000.0]),
        ]
        wrap_groups = _group_ocr_lines(wrap_items, w_mpt=600000.0)
        self.assertEqual(len(wrap_groups), 1)


class TestWaveATilingAndHorizontalRuled(unittest.TestCase):
    def test_stitch_tiled_lines(self) -> None:
        words = [
            {
                "text": "Hello",
                "block": 1,
                "paragraph": 1,
                "line": 1,
                "quad": [[100, 100], [160, 100], [160, 120], [100, 120]],
            },
            {
                "text": "world",
                "block": 1001,
                "paragraph": 1,
                "line": 1,
                "quad": [[175, 101], [235, 101], [235, 121], [175, 121]],
            },
            {
                "text": "Other",
                "block": 1002,
                "paragraph": 1,
                "line": 1,
                "quad": [[100, 200], [160, 200], [160, 220], [100, 220]],
            },
            {
                "text": "Far",
                "block": 2001,
                "paragraph": 1,
                "line": 1,
                "quad": [[400, 100], [440, 100], [440, 120], [400, 120]],
            },
        ]
        out = stitch_tiled_lines(words)
        by_txt = {w["text"]: (w["block"], w["paragraph"], w["line"]) for w in out}
        self.assertEqual(by_txt["Hello"], by_txt["world"])
        self.assertNotEqual(by_txt["Hello"], by_txt["Other"])
        self.assertNotEqual(by_txt["Hello"], by_txt["Far"])

    def test_horizontal_ruled_table_positive_and_negative(self) -> None:
        segs = [_Seg("H", 100.0, float(y), 900.0, float(y)) for y in (200, 260, 320, 380)]
        ev = SimpleNamespace(x_axes=(), y_axes=(200.0, 260.0, 320.0, 380.0), segments=segs)
        toks = []
        tid = 0
        for row_idx, y0 in enumerate((160, 220, 280, 340)):
            toks.append((tid, (110.0, float(y0), 170.0, float(y0 + 20)), f"Row{row_idx}"))
            tid += 1
            toks.append((tid, (300.0, float(y0), 520.0, float(y0 + 20)), f"Description{row_idx}"))
            tid += 1
            toks.append((tid, (540.0, float(y0), 680.0, float(y0 + 20)), f"Val{row_idx}"))
            tid += 1
        # Unrelated header far above and footer far below.
        toks.append((tid, (110.0, 40.0, 400.0, 62.0), "Header"))
        toks.append((tid + 1, (110.0, 500.0, 400.0, 522.0), "Footer"))

        found = detect_horizontal_ruled_table(ev, toks, 1000, 800)
        self.assertEqual(len(found), 1)
        xs, ys, cells, diag = found[0]
        self.assertEqual(len(xs), 3)
        self.assertGreaterEqual(len(ys), 4)
        self.assertTrue(str(diag["solver"]).startswith("hruled_"))
        self.assertGreater(ys[0], 100)
        self.assertLess(ys[-1], 450)
        self.assertGreaterEqual(len(cells), 6)

        # Negative: plain text with underlines and no left/right river must be rejected.
        plain_toks = [
            (i, (100.0, float(y), 850.0, float(y + 20)), f"ContinuousLine{i}")
            for i, y in enumerate((160, 220, 280, 340))
        ]
        self.assertEqual(detect_horizontal_ruled_table(ev, plain_toks, 1000, 800), [])


if __name__ == "__main__":
    unittest.main()
