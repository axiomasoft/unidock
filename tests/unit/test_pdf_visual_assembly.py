"""Unit tests for Stage-2 PDF visual projection, block grouping, seals, orientation, grid, and matrix."""

from __future__ import annotations

import json
from pathlib import Path
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw

from adapters.ocr.geometry.color import _extract_seal_boxes
from adapters.ocr.layout import page as ocr_page
from adapters.ocr.layout import ruled
from adapters.ocr.layout.milp_tiling import solve_rectangular_tiling
from benchmarks.corpus.snapshot_visual_blocks import (
    assemble_pdf_page_blocks,
    pdf_mpt_poly_to_visual_bbox,
)
from benchmarks.ocr import matrix
from ops.scratch import Scratch


class PdfVisualAssemblyTests(unittest.TestCase):
    def test_visual_top_down_bbox_y_flip_crop_and_rotate90(self) -> None:
        # Page 600x800 pt, CropBox=[0,0,600,800], Y-up point near top (y=750pt) -> visual y=50pt (50000 mpt).
        poly = [[100_000, 740_000], [200_000, 740_000], [200_000, 760_000], [100_000, 760_000]]
        vis = pdf_mpt_poly_to_visual_bbox(poly, crop=[0, 0, 600, 800], unit=1.0, rotate=0, w_mpt=600_000, h_mpt=800_000)
        self.assertEqual(vis, [100_000.0, 40_000.0, 200_000.0, 60_000.0])

        # Non-zero CropBox origin shifts cleanly into [0..w_mpt, 0..h_mpt].
        vis_shifted = pdf_mpt_poly_to_visual_bbox(
            [[10_000, 880_000], [50_000, 880_000], [50_000, 900_000], [10_000, 900_000]],
            crop=[-14, 15, 626, 920],
            unit=1.0,
            rotate=0,
            w_mpt=640_000,
            h_mpt=905_000,
        )
        self.assertEqual(vis_shifted, [24_000.0, 20_000.0, 64_000.0, 40_000.0])

        # Rotate=90 swaps axes cleanly into 800x600 visual space.
        vis_r90 = pdf_mpt_poly_to_visual_bbox(
            [[50_000, 100_000], [100_000, 100_000], [100_000, 150_000], [50_000, 150_000]],
            crop=[0, 0, 600, 800],
            unit=1.0,
            rotate=90,
            w_mpt=800_000,
            h_mpt=600_000,
        )
        self.assertEqual(vis_r90, [100_000.0, 50_000.0, 150_000.0, 100_000.0])

    def test_geometric_block_grouping_splits_gaps_and_drops_noisy_gap_block(self) -> None:
        # Three lines in PDF Y-up coords: two close top lines + one far bottom line.
        rows = [
            {"kind": "region", "crop": ["0", "0", "600", "800"], "unit": "1", "rotate": 0, "gaps": ["suspicious_text_layer", "suspicious_text_layer"]},
            {"kind": "word", "profile": "ocr", "text": "HeaderA", "pdf_mpt": [[40_000, 760_000], [140_000, 760_000], [140_000, 772_000], [40_000, 772_000]]},
            {"kind": "word", "profile": "ocr", "text": "HeaderB", "pdf_mpt": [[40_000, 745_000], [140_000, 745_000], [140_000, 757_000], [40_000, 757_000]]},
            {"kind": "word", "profile": "ocr", "text": "125,50", "pdf_mpt": [[40_000, 200_000], [140_000, 200_000], [140_000, 212_000], [40_000, 212_000]]},
            {"kind": "line", "profile": "ocr", "block": 1, "paragraph": 1, "words": [2]},
            {"kind": "line", "profile": "ocr", "block": 2, "paragraph": 1, "words": [3]},
            {"kind": "line", "profile": "ocr", "block": 1, "paragraph": 1, "words": [4]},
        ]
        blocks = assemble_pdf_page_blocks(rows, page_no=1, w_mpt=600_000, h_mpt=800_000)
        # No synthetic gap:suspicious_text_layer block emitted because OCR succeeded.
        self.assertFalse(any(b["text"] == "gap:suspicious_text_layer" for b in blocks))
        self.assertEqual(len(blocks), 2)
        self.assertEqual(blocks[0]["role"], "header")
        self.assertEqual(blocks[0]["value_state"], "present")
        self.assertIn("HeaderA\nHeaderB", blocks[0]["text"])
        self.assertEqual(blocks[1]["criticality"], "critical")
        self.assertEqual(blocks[1]["value_state"], "present")
        self.assertEqual(blocks[1]["text"], "125,50")

    def test_seal_noise_filter_drops_speckles_keeps_real_stamp(self) -> None:
        w, h = 1200, 1600
        mask = bytearray(w * h)
        # Inject 60 isolated 3x3 chromatic speckles.
        for i in range(60):
            ox = 50 + (i * 17) % 1050
            oy = 50 + (i * 31) % 1450
            for dy in range(3):
                for dx in range(3):
                    mask[(oy + dy) * w + (ox + dx)] = 1
        # Inject one genuine circular/square stamp 100x100 px.
        for y in range(200, 300):
            row = y * w
            for x in range(800, 900):
                mask[row + x] = 1
        seals = _extract_seal_boxes(bytes(mask), w, h)
        self.assertEqual(len(seals), 1)
        x0, y0, x1, y1 = seals[0].bbox
        self.assertGreaterEqual(x1 - x0, 80)
        self.assertGreaterEqual(y1 - y0, 80)

    def test_1x1_drawing_frame_rejected_and_dcel_degraded_flag(self) -> None:
        im = Image.new("RGB", (600, 800), (255, 255, 255))
        draw = ImageDraw.Draw(im)
        draw.rectangle((40, 60, 560, 740), outline=(20, 20, 20), width=3)
        xs, ys, cells, _ = ruled.detect(im, dpi=150)
        self.assertEqual(cells, [])
        self.assertEqual(xs, [])
        self.assertEqual(ys, [])

        # Clean unambiguous 2x2 grid with no highspy installed -> degraded_grid=False.
        h_s = [[3.0, 3.0]]
        v_s = [[3.0], [3.0]]
        with patch.dict("sys.modules", {"highspy": None}):
            clean_res = solve_rectangular_tiling(h_s, v_s)
        self.assertEqual(clean_res.backend, "dcel_fallback")
        self.assertFalse(clean_res.degraded_grid)
        self.assertEqual(len(clean_res.rectangles), 4)

        # Explicit timeout always flags degraded_grid=True.
        to_res = solve_rectangular_tiling(h_s, v_s, force_timeout=True)
        self.assertTrue(to_res.degraded_grid)

    def test_page_read_does_not_double_count_pdf_rotate(self) -> None:
        im = Image.new("RGB", (400, 300), (255, 255, 255))
        draw = ImageDraw.Draw(im)
        draw.text((40, 40), "Hello", fill=(20, 20, 20))
        meta = {
            "page": 1,
            "geometry": {"object": [1, 0], "rotate": 90, "media": [0, 0, 300, 400], "crop": [0, 0, 300, 400], "unit": 1},
            "native": {"visible": "", "hidden": "", "glyphs": []},
            "raster": [],
            "operators": {},
        }
        with patch.object(
            ocr_page.worker,
            "tesseract",
            return_value=[{"text": "Hello", "confidence": 95.0, "quad": [[10, 10], [80, 10], [80, 28], [10, 28]]}],
        ):
            res = ocr_page.read("dummy.pdf", 1, "ocr", preview=(meta, im))
        self.assertEqual(res["correction_cw"], 0)
        self.assertEqual(res["transform_dag"]["orientation"]["quadrant_cw"], 0)

    def test_matrix_gold_only_blocks_and_silver_preview_runs(self) -> None:
        with Scratch() as tmp:
            root = Path(tmp)
            empty_snaps = root / "snaps"
            empty_snaps.mkdir()
            (empty_snaps / "SHA256SUMS").write_text("", encoding="utf-8")
            out_json = root / "matrix.json"
            # Default --gold-only blocks --run-eval with exit code 2.
            rc = matrix.main(["--snapshots", str(empty_snaps), "--run-eval", "--out", str(out_json)])
            self.assertEqual(rc, 2)
            # --dry-run succeeds and writes schema-valid ocr-matrix/1.
            rc_dry = matrix.main(["--snapshots", str(empty_snaps), "--dry-run", "--out", str(out_json)])
            self.assertEqual(rc_dry, 0)
            data = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(data["schema"], "ocr-matrix/1")
            self.assertTrue(data["local_engines"]["tesseract"]["fallback_fixed"])


if __name__ == "__main__":
    unittest.main()
