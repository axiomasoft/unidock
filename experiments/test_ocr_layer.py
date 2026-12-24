"""Offline controls with the pinned E05 dependencies."""

from pathlib import Path
import unittest
from unittest.mock import patch

from PIL import Image

from adapters.ocr import local, retry


class Layer(unittest.TestCase):
    def test_partial_engine(self):
        meta = dict(rotate=0, object=[3, 0], crop=[0, 0, 50, 50], unit=1)
        native = dict(visible="title", hidden="hidden", glyphs=[])
        page = dict(geometry=meta, native=native, images=[], inverse=None, words=[])
        with (
            patch.object(local.worker, "inventory", return_value=dict(pages=1, poppler=1, gaps=[])),
            patch.object(local.worker, "render", return_value=({}, None)),
            patch.object(local, "read", side_effect=[RuntimeError(), page]),
        ):
            rows = local.observe(Path("unused"), dict(page=1, object=[3, 0], rotate=0, images=[]))
        self.assertEqual(rows[0]["gaps"], ["prepared_unavailable", "hidden_layer"])
        self.assertEqual([r["layer"] for r in rows[1:]], ["visible", "hidden"])

    def test_suspect_separator(self):
        cells = [
            dict(box=[0, 0, 100, 100], readings=dict(a=dict(text="21.52"), b=dict(text=t)))
            for t in ("21,52", "21,52,")
        ]
        self.assertEqual(retry.disputed(Image.new("L", (100, 100), 255), cells, 1), [1])

    def test_repeat_address(self):
        cell = dict(box=[0, 0, 100, 100], readings={})
        with patch.object(
            local.worker,
            "tesseract",
            return_value=[dict(text="-23", quad=[[20, 20], [30, 20], [30, 30], [20, 30]])],
        ):
            result = retry.local(
                Image.new("L", (100, 100)), cell, (1, 0, 0, 1, 0, 0), None, "local7", [], offset=17
            )
        self.assertEqual(result["status"], "read")
        self.assertEqual(cell["readings"]["local7"]["words"], [17])
        self.assertFalse(local.fits([dict(text="x" * 65537)]))
