"""Offline geometry controls, only run with E05 dependencies."""
import unittest
from PIL import Image, ImageDraw

from benchmarks.ocr.pdf_scan import agreement, candidates
from experiments.scan import clockwise, decide, score, pt, inverse
from experiments.scan_tables import cells, continuation, grid, skew


class Scan(unittest.TestCase):
    def test_quarter_turns(self):
        for angle, expected in [(0, (3, 5)), (90, (25, 3)), (180, (17, 25)), (270, (5, 17))]:
            matrix = clockwise((20, 30), angle)
            self.assertEqual(pt(matrix, (3, 5)), expected)
            self.assertEqual(pt(inverse(matrix), expected), (3, 5))

    def test_ambiguous(self):
        self.assertIsNone(decide({0: 83, 90: 84, 180: 10, 270: 11}))
        self.assertIsNone(decide({0: 74, 90: 0, 180: 10, 270: 11}))
        word = dict(text="текст", confidence=99, quad=[[0,0],[8,0],[8,90],[0,90]])
        self.assertEqual(score([word]*10, True), 0)
        self.assertEqual(score([word]*10, False), 99)
        self.assertEqual(decide({0: 75, 90: 65, 180: 10, 270: 11}), 0)

    def test_grid(self):
        image = Image.new("L", (800, 600), 255)
        draw = ImageDraw.Draw(image)
        for x in (100, 300, 500, 700):
            draw.line((x, 200 if x == 300 else 100, x, 500), fill=0, width=3)
        for y in range(100, 501, 100):
            draw.line((100, y, 700, y), fill=0, width=3)
        xs, ys = grid(image)
        spans = list(cells(image, xs, ys))
        self.assertEqual(len(spans), 11)
        self.assertEqual(spans[0][:3], (0, 0, 2))
        self.assertTrue(continuation(xs, [x+10 for x in xs]))
        self.assertFalse(continuation(xs, [100, 330, 500, 700]))
        self.assertFalse(continuation([], []))
        self.assertAlmostEqual(skew(image.rotate(-1.3, fillcolor=255)), 1.3, delta=.15)
        self.assertEqual(skew(image), 0)

    def test_address_agreement(self):
        word = dict(text="-0,90", pdf_pt=[[0,0],[10,0],[10,10],[0,10]])
        page = dict(anchor="a", words=[word])
        self.assertEqual(agreement([page], [dict(page, words=[word, word])]), {"decimal": 1})
        self.assertFalse(agreement([page], [dict(page, words=[dict(word,text="0,90")])]))
        self.assertFalse(agreement([page], [dict(page, words=[
            dict(word, pdf_pt=[[0,6],[10,6],[10,16],[0,16]])])]))
        with self.assertRaises(ValueError):
            agreement([page], [dict(page, anchor="b")])
        self.assertNotIn("-0,90-0,90", candidates([page, page]))
