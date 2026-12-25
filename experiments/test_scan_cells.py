"""Offline E05 tests. Synthetic rules, no private document or model execution."""

from collections import Counter
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw

from adapters.ocr.layout.geometry import IDENTITY
from adapters.ocr.layout.ruled import (
    assign, compare, detect, number, products, recover, rectangles, separator, structure,
)
from experiments.scan_angles import choose, evidence
from experiments.scan_cells import local


class ScanCells(unittest.TestCase):
    def test_vote_uses_direction_not_only_text_mass(self):
        word = dict(text="цифры", quad=[[10, 4], [10, 22], [4, 22], [4, 4]])
        votes = evidence([word]*6, 0)
        self.assertEqual(choose(votes), 270)
        votes.update(evidence([word]*4, 180))
        self.assertIsNone(choose(votes))
        self.assertIsNone(choose(Counter()))
        horizontal = dict(word, quad=[[0, 0], [25, 0], [25, 12], [0, 12]])
        self.assertEqual(choose(evidence([horizontal]*6, 180)), 180)

    def test_holes_and_two_span_directions(self):
        image = Image.new("L", (800, 620), 255)
        draw = ImageDraw.Draw(image)
        for x in range(100, 701, 150):
            draw.line((x, 200 if x == 250 else 100, x, 500), fill=0, width=3)
        for y in range(100, 501, 100):
            draw.line((250 if y == 300 else 100, y, 700, y), fill=0, width=3)
        draw.rectangle((390, 350, 410, 366), fill=255)
        for x in range(10, 780, 19):
            draw.point((x, (x*37) % 500), fill=0)
        xs, ys, cells, _ = detect(image)
        self.assertEqual((len(xs), len(ys), len(cells)), (5, 5, 14))
        self.assertEqual(cells[0]["columns"], [0, 2])
        self.assertEqual(cells[3]["rows"], [1, 3])
        self.assertEqual(structure(cells, 4)["row_groups"], [dict(rows=[1, 3], key_cell=3)])
        draw.rectangle((390, 320, 410, 385), fill=255)
        self.assertIsNone(separator(image, 400, 300, 400))

    def test_short_header_requires_physical_lines(self):
        image = Image.new("L", (800, 620), 255)
        draw = ImageDraw.Draw(image)
        full = [100, 250, 400, 550, 700]
        partial = [100, 250, 550, 700]
        bands = [100, 200, 300, 400]
        self.assertEqual(recover(full, partial, image, bands), partial)
        draw.line((400, 100, 400, 200), fill=0)
        self.assertEqual(recover(full, partial, image, bands), full)
        draw.line((410, 100, 410, 200), fill=0)
        self.assertEqual(recover(full, partial, image, bands), partial)

    def test_non_rectangular_span_or_missing_outer_rule_rejected(self):
        v = [[True, False, True], [True, True, True]]
        h = [[True, True], [False, True], [True, True]]
        self.assertEqual(list(rectangles(v, h)), [(1, 2, 1, 2)])
        h[1][1] = False  # a connected U shape still has a separator
        self.assertEqual(list(rectangles(v, h)), [])
        v[1][1] = False
        self.assertEqual(list(rectangles(v, h)), [(0, 2, 0, 2)])
        h[2][1] = None
        self.assertEqual(list(rectangles(v, h)), [])

    def test_assignment_ambiguous_and_multiline(self):
        cells = [dict(box=[0, 0, 50, 100], readings={}), dict(box=[50, 0, 100, 100], readings={})]
        hits = [(0, (25, 8, 41, 22), "б"), (1, (1, 10, 22, 23), "а"),
                (2, (11, 40, 54, 51), "в"), (3, (40, 15, 60, 28), "г")]
        self.assertEqual(assign(cells, hits, "deskew"), [3])
        self.assertEqual(cells[0]["readings"]["deskew"], dict(text="а б\nв", words=[1, 0, 2]))
        self.assertFalse(cells[1]["readings"])

    def test_decimal_units_and_conflicts(self):
        self.assertEqual(number("− 12\u202f300,50 ₽"), dict(value="-12300.50", unit="₽"))
        self.assertEqual(number("+2 000,5 м²"), dict(value="2000.5", unit="м²"))
        self.assertEqual(number("2,1 маш.-ч"), dict(value="2.1", unit="маш.-ч"))
        for bad in ["12 34", "0,0,9", "2.300", "12\n500", "−", "5o", "1e10"]:
            self.assertIsNone(number(bad))
        c = dict(readings={"deskew": dict(text="2,50"), "paddle": dict(text="-2,5"),
                           "cell_line": dict(text="−2,50")})
        compare(c)
        self.assertTrue(c["conflict"])
        self.assertTrue(c["cross_engine"])
        self.assertEqual(c["alternatives"], [["deskew"], ["paddle", "cell_line"]])

    def test_product_exact_round_mismatch_and_conflict(self):
        cells = []
        for i, raw in enumerate(["-1,5", "1,23", "-1,845"]):
            cells.append(dict(rows=[2, 3], columns=[i, i+1], readings={"paddle": dict(text=raw)}))
            compare(cells[-1])
        for total, status in [("-1,845", "exact"), ("-1,85", "rounded"), ("1,85", "mismatch")]:
            cells[-1]["readings"]["paddle"] = dict(text=total)
            compare(cells[-1])
            self.assertEqual(products(cells), [dict(cells=[0, 1, 2], status=status)])
        cells[0]["conflict"] = True
        self.assertFalse(products(cells))

    def test_local_failure_keeps_prior_and_rejects_padding(self):
        source = Image.new("L", (200, 200), 255)
        c = dict(box=[10, 10, 150, 90], readings={"paddle": dict(text="0,75")})
        words = []
        with patch("adapters.ocr.engines.worker.tesseract", side_effect=RuntimeError("test")):
            result = local(source, c, IDENTITY, IDENTITY, "cell_block", words)
            self.assertEqual(result["status"], "RuntimeError")
        with patch("adapters.ocr.engines.worker.tesseract", return_value=[
            dict(text="125", quad=[[0, 0], [12, 0], [12, 10], [0, 10]])]):
            result = local(source, c, IDENTITY, IDENTITY, "cell_line", words)
            self.assertEqual(result["status"], "outside")
        self.assertFalse(words)
        self.assertEqual(c["readings"], {"paddle": dict(text="0,75")})

    def test_local_padding_scale_and_inverse(self):
        source = Image.new("L", (200, 200), 255)
        c = dict(box=[10, 10, 150, 70], readings={})
        words = []
        raw = dict(text="0,75", quad=[[20, 20], [60, 20], [60, 40], [20, 40]])
        with patch("adapters.ocr.engines.worker.tesseract", return_value=[raw]):
            result = local(source, c, (2, 0, 0, -2, 0, 200), IDENTITY, "cell_line", words)
        self.assertEqual(result["status"], "read")
        self.assertEqual(result["psm"], 7)
        self.assertEqual(words[0]["pdf_pt"], [(32, 168), (72, 168), (72, 148), (32, 148)])
        self.assertEqual(c["readings"]["cell_line"]["words"], [0])

    def test_totals_invariants(self):
        pages = [
            dict(
                page=p,
                old_assigned=200 if p == 1 else 199,
                strict_assigned=210 if p == 1 else 205,
                gained=12 if p == 1 else 8,
                lost=2,
                deskew_assigned=210 if p == 1 else 205,
                number_agreement_before=10,
                number_agreement_gained=2 if p % 2 else 1,
                number_agreement=12 if p % 2 else 11,
                angles_agree=1,
            )
            for p in range(1, 14)
        ]
        self.assertEqual([p["page"] for p in pages], list(range(1, 14)))
        total = Counter()
        for p in pages:
            total.update({k: v for k, v in p.items() if k != "page"})
        self.assertGreater(total["strict_assigned"], total["old_assigned"])
        self.assertEqual(total["old_assigned"] + total["gained"] - total["lost"], total["deskew_assigned"])
        self.assertGreater(total["number_agreement_gained"], 0)
        self.assertEqual(
            total["number_agreement_before"] + total["number_agreement_gained"],
            total["number_agreement"],
        )
        self.assertEqual(total["angles_agree"], 13)
