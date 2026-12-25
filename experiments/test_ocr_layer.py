"""Offline controls with the pinned E05 dependencies."""

from pathlib import Path
import socket
import struct
import unittest
from unittest.mock import patch

from PIL import Image

from adapters.ocr.engines import local
from adapters.ocr.cascade import retry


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

    def test_table_unavailable_preserves_words(self):
        meta = dict(rotate=0, object=[3, 0], crop=[0, 0, 50, 50], unit=1)
        native = dict(visible="", hidden="", glyphs=[])
        word = dict(text="12,34", quad=[[1, 1], [10, 1], [10, 10], [1, 10]],
                    confidence=95, block=1, paragraph=1, line=1, pdf_pt=[[1, 1], [2, 1], [2, 2], [1, 2]])
        page = dict(geometry=meta, native=native, images=[dict(placement=dict(image="1 0"), ordinal=0,
                    info=dict(width=10, height=10))], inverse=(1, 0, 0, 1, 0, 0),
                    correction_cw=0, dpi=300, words=[word])
        with (
            patch.object(local.worker, "inventory", return_value=dict(pages=1, poppler=1, gaps=[])),
            patch.object(local.worker, "render", return_value=({}, None)),
            patch.object(local, "read", side_effect=[page, RuntimeError("ocr fail")]),
            patch.object(local, "table", side_effect=RuntimeError("grid fail")),
        ):
            rows = local.observe(Path("unused"), dict(page=1, object=[3, 0], rotate=0, images=[[1, 0]]))
        self.assertIn("ocr_unavailable", rows[0]["gaps"])
        self.assertIn("table_unavailable", rows[0]["gaps"])
        self.assertTrue(any(r["kind"] == "word" and r["profile"] == "prepared" for r in rows))

    def test_retry_unavailable_preserves_initial_table(self):
        img = Image.new("L", (120, 80), 255)
        initial_cell = dict(rows=[0, 1], columns=[0, 1], box=[0, 0, 100, 60], readings={})
        with (
            patch.object(local.worker, "poppler", return_value=img),
            patch.object(local.grid, "skew", return_value=0.0),
            patch.object(local.ruled, "detect", return_value=([0, 100], [0, 60], [initial_cell], {})),
            patch.object(local.ruled, "structure", return_value=dict(column_index_row=None, row_groups=[])),
            patch.object(local.ruled, "products", return_value=[]),
            patch.object(local.retry, "disputed", side_effect=RuntimeError("retry boom")),
        ):
            rows = [dict(kind="region", gaps=[])]
            out = local.table(Path("unused"), 1, dict(dpi=300, correction_cw=0,
                              inverse=(1, 0, 0, 1, 0, 0)), {}, rows)
        self.assertIn("retry_unavailable", rows[0]["gaps"])
        self.assertEqual([r["kind"] for r in out], ["table", "cell"])

    def test_socket_truncated_and_method_mismatch(self):
        method = "aa" * 32
        # Truncated request frame
        s1, s2 = socket.socketpair()
        try:
            s2.sendall(struct.pack(">I", 64) + b"{")
            s2.shutdown(socket.SHUT_WR)
            with self.assertRaises((ValueError, OSError)):
                local.handle(s1, method, [])
        finally:
            s1.close()
            s2.close()
        # Method mismatch
        s1, s2 = socket.socketpair()
        try:
            body = b'{"method":"' + b"bb" * 32 + b'","v":1,"bytes":10,"page":1}'
            s2.sendall(struct.pack(">I", len(body)) + body)
            s2.shutdown(socket.SHUT_WR)
            with self.assertRaises((ValueError, KeyError)):
                local.handle(s1, method, [])
        finally:
            s1.close()
            s2.close()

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
                Image.new("L", (100, 100)), cell, (1, 0, 0, 1, 0, 0), None, "cell_line", [], offset=17
            )
        self.assertEqual(result["status"], "read")
        self.assertEqual(cell["readings"]["cell_line"]["words"], [17])
        self.assertFalse(local.fits([dict(text="x" * 65537)]))
