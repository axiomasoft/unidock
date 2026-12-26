"""Offline checks for raised OCR page, row, cell, and streaming PDF limits."""
import hashlib
import io
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from adapters.ocr.engines import worker
from adapters.ocr.service import local
from ops.scratch import Scratch

ROOT = Path(__file__).resolve().parents[2]


class OcrVolumeLimitsTests(unittest.TestCase):
    def test_max_ocr_pages_accepts_above_1024(self):
        with patch.dict(os.environ, {"FS_OCR_MAX_PAGES": "2048"}):
            self.assertEqual(local.max_ocr_pages(), 2048)
        with patch.dict(os.environ, {"FS_OCR_MAX_PAGES": "100000"}):
            self.assertEqual(local.max_ocr_pages(), 100000)
        with patch.dict(os.environ, {"FS_OCR_MAX_PAGES": "100001"}):
            with self.assertRaises(ValueError):
                local.max_ocr_pages()

    def test_fits_allows_more_than_4096_rows_and_1mib_total(self):
        rows = [{"kind": "word", "text": "x" * 260, "row": i} for i in range(1, 5001)]
        encoded_len = len(worker.encode(rows))
        self.assertGreater(len(rows), 4096)
        self.assertGreater(encoded_len, 1 << 20)
        self.assertTrue(local.fits(rows))
        self.assertGreater(local.MAX_TABLE_CELLS, 1500)

    def test_stream_pdf_above_16mib_and_sha_check(self):
        size = 18 << 20
        header = b"%PDF-1.7\n"
        payload = header + (b"0" * (size - len(header)))
        digest = hashlib.sha256(payload).hexdigest()
        with Scratch() as folder:
            dest = Path(folder) / "large.pdf"
            written = worker.stream_pdf_to_path(io.BytesIO(payload), size, dest, digest)
            self.assertEqual(written, size)
            self.assertEqual(dest.stat().st_size, size)

            bad_dest = Path(folder) / "bad.pdf"
            with self.assertRaises(ValueError):
                worker.stream_pdf_to_path(io.BytesIO(payload), size, bad_dest, "0" * 64)

            non_pdf = Path(folder) / "non.pdf"
            fake = b"NOTPDF" + b"0" * 16
            with self.assertRaises(ValueError):
                worker.stream_pdf_to_path(
                    io.BytesIO(fake), len(fake), non_pdf, hashlib.sha256(fake).hexdigest()
                )

    def test_observation_schema_raised_limits(self):
        schema = json.loads((ROOT / "schemas/ocr/v1/observation.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(schema["properties"]["page"]["maximum"], 100000)
        self.assertGreaterEqual(schema["$defs"]["row"]["maximum"], 1048576)


if __name__ == "__main__":
    unittest.main()
