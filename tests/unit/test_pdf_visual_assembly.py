"""Unit tests for Stage-2 PDF visual projection, block grouping, seals, orientation, grid, and matrix."""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw

from adapters.ocr.detection import filters as ruled_filters
from adapters.ocr.detection import ruled
from adapters.ocr.detection.channels import cv_line_probes as cv_probes
from adapters.ocr.detection.channels import cv_lines as cv_lsd
from adapters.ocr.detection.filters import passes_table_quality_gate
from adapters.ocr.detection.ink_assign import Token, glue_unary_signs
from adapters.ocr.detection.milp.milp_tiling import score_grid_edges, solve_rectangular_tiling
from adapters.ocr.geometry.color import _extract_seal_boxes
from adapters.ocr.geometry.mono_seal import detect_monochrome_circular_seals
from adapters.ocr.geometry.skew import estimate_skew
from adapters.ocr.geometry.tiling import deduplicate_tile_words
from adapters.ocr.service import page_prep as ocr_page
from adapters.ocr.verification import cell_clean
from benchmarks.corpus.snapshot_visual import _is_non_document_photo
from benchmarks.corpus.snapshot_visual_blocks import (
    assemble_pdf_page_blocks,
    extract_cell_reading,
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
            {
                "kind": "region",
                "crop": ["0", "0", "600", "800"],
                "unit": "1",
                "rotate": 0,
                "gaps": ["suspicious_text_layer", "suspicious_text_layer"],
            },
            {
                "kind": "word",
                "profile": "ocr",
                "text": "HeaderA",
                "pdf_mpt": [[40_000, 760_000], [140_000, 760_000], [140_000, 772_000], [40_000, 772_000]],
            },
            {
                "kind": "word",
                "profile": "ocr",
                "text": "HeaderB",
                "pdf_mpt": [[40_000, 745_000], [140_000, 745_000], [140_000, 757_000], [40_000, 757_000]],
            },
            {
                "kind": "word",
                "profile": "ocr",
                "text": "125,50",
                "pdf_mpt": [[40_000, 200_000], [140_000, 200_000], [140_000, 212_000], [40_000, 212_000]],
            },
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
            "geometry": {
                "object": [1, 0],
                "rotate": 90,
                "media": [0, 0, 300, 400],
                "crop": [0, 0, 300, 400],
                "unit": 1,
            },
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

    def test_glue_unary_signs_no_duplicate_when_number_precedes_sign(self) -> None:
        # Number slightly higher (cy=19.5) than minus sign (cy=20.0) so j < i in sort order.
        num_tok = Token(token_id=1, box=(30.0, 14.0, 70.0, 25.0), text="1000")
        sign_tok = Token(token_id=2, box=(20.0, 15.0, 28.0, 25.0), text="-")
        out = glue_unary_signs([num_tok, sign_tok])
        self.assertEqual([t.text for t in out], ["-1000"])

    def test_deduplicate_tile_words_drops_truncated_seam_fragments(self) -> None:
        words = [
            {"text": "ABCDEFGHIJ", "confidence": 90.0, "quad": [[100, 10], [220, 10], [220, 28], [100, 28]]},
            {"text": "HIJ", "confidence": 92.0, "quad": [[185, 11], [220, 11], [220, 27], [185, 27]]},
        ]
        kept = deduplicate_tile_words(words)
        self.assertEqual([w["text"] for w in kept], ["ABCDEFGHIJ"])

    def test_cv_lsd_rejects_flat_text_bands_and_keeps_crisp_grid(self) -> None:
        im = Image.new("L", (600, 400), 255)
        draw = ImageDraw.Draw(im)
        # Crisp 3x3 ruled grid in upper half.
        for x in (40, 200, 380, 540):
            draw.line((x, 40, x, 190), fill=0, width=2)
        for y in (40, 90, 140, 190):
            draw.line((40, y, 540, y), fill=0, width=2)
        # Simulated dense horizontal text bands below (tall strokes with narrow gaps).
        for base_y in (240, 280, 320):
            for x in range(60, 500, 12):
                draw.rectangle((x, base_y, x + 7, base_y + 14), fill=0)
        ev = cv_lsd.extract_cv_lines(im, dpi=150)
        self.assertEqual(len(ev.y_axes), 4)
        self.assertEqual(len(ev.x_axes), 4)

    def test_prepared_preferred_over_ocr_excludes_tables_and_uses_real_gap_bbox(self) -> None:
        rows = [
            {"kind": "region", "crop": ["0", "0", "600", "800"], "unit": "1", "rotate": 0, "gaps": ["degraded_grid"]},
            {"kind": "table", "x": [50, 300], "y": [100, 200]},
            {
                "kind": "cell",
                "rows": [0, 1],
                "columns": [0, 1],
                "pdf_mpt": [[50_000, 600_000], [300_000, 600_000], [300_000, 700_000], [50_000, 700_000]],
                "readings": {"prepared": {"text": "123", "words": []}},
            },
            {
                "kind": "word",
                "profile": "ocr",
                "text": "GARBAGE",
                "pdf_mpt": [[60_000, 300_000], [200_000, 300_000], [200_000, 315_000], [60_000, 315_000]],
            },
            {
                "kind": "word",
                "profile": "prepared",
                "text": "CleanLine",
                "pdf_mpt": [[60_000, 300_000], [200_000, 300_000], [200_000, 315_000], [60_000, 315_000]],
            },
            {
                "kind": "word",
                "profile": "prepared",
                "text": "InsideTbl",
                "pdf_mpt": [[80_000, 640_000], [180_000, 640_000], [180_000, 655_000], [80_000, 655_000]],
            },
            {
                "kind": "word",
                "profile": "prepared",
                "text": '"',
                "pdf_mpt": [[20_000, 100_000], [580_000, 100_000], [580_000, 700_000], [20_000, 700_000]],
            },
            {"kind": "line", "profile": "ocr", "block": 1, "paragraph": 1, "words": [4]},
            {"kind": "line", "profile": "prepared", "block": 1, "paragraph": 1, "words": [5]},
            {"kind": "line", "profile": "prepared", "block": 2, "paragraph": 1, "words": [6]},
            {"kind": "line", "profile": "prepared", "block": 3, "paragraph": 1, "words": [7]},
        ]
        blocks = assemble_pdf_page_blocks(rows, page_no=1, w_mpt=600_000, h_mpt=800_000)
        texts = [b["text"] for b in blocks]
        self.assertIn("CleanLine", texts)
        self.assertNotIn("GARBAGE", texts)
        self.assertNotIn("InsideTbl", texts)
        self.assertNotIn('"', texts)
        gap_b = next(b for b in blocks if b["text"] == "gap:degraded_grid")
        self.assertEqual(gap_b["bbox"], [50_000.0, 100_000.0, 300_000.0, 200_000.0])

    def test_non_document_photo_detector_rejects_noisy_dark_photo(self) -> None:
        photo = Image.new("RGB", (200, 200), (80, 90, 70))
        noisy_words = [{"text": "24", "confidence": 32.0}, {"text": "abc", "confidence": 28.0}]
        self.assertTrue(_is_non_document_photo(photo, noisy_words))
        paper = Image.new("RGB", (200, 200), (250, 250, 248))
        self.assertFalse(_is_non_document_photo(paper, noisy_words))

    def test_deduplicate_tile_words_preserves_reading_order(self) -> None:
        words = [
            {
                "text": "short",
                "block": 1,
                "paragraph": 1,
                "line": 1,
                "confidence": 90.0,
                "quad": [[10, 10], [50, 10], [50, 25], [10, 25]],
            },
            {
                "text": "muchlongerword",
                "block": 1,
                "paragraph": 1,
                "line": 1,
                "confidence": 91.0,
                "quad": [[60, 10], [200, 10], [200, 25], [60, 25]],
            },
            {
                "text": "end",
                "block": 1,
                "paragraph": 1,
                "line": 1,
                "confidence": 89.0,
                "quad": [[210, 10], [240, 10], [240, 25], [210, 25]],
            },
        ]
        kept = deduplicate_tile_words(words)
        self.assertEqual([w["text"] for w in kept], ["short", "muchlongerword", "end"])

    def test_table_quality_gate_rejects_1x1_and_empty_grids(self) -> None:
        xs = [0, 100, 200]
        ys = [0, 50, 100]
        toks = [Token(1, (10, 10, 50, 30), "A"), Token(2, (110, 10, 150, 30), "B")]
        self.assertFalse(passes_table_quality_gate([(0, 1, 0, 1)], xs, ys, toks))
        self.assertFalse(
            passes_table_quality_gate([(0, 1, 0, 1), (0, 1, 1, 2)], xs, ys, [Token(1, (500, 500, 550, 520), "X")])
        )
        self.assertTrue(passes_table_quality_gate([(0, 1, 0, 1), (0, 1, 1, 2)], xs, ys, toks))

    def test_same_baseline_join_and_footnote_not_critical(self) -> None:
        rows = [
            {"kind": "region", "crop": ["0", "0", "600", "800"], "unit": "1", "rotate": 0, "gaps": []},
            {
                "kind": "word",
                "profile": "prepared",
                "text": "120",
                "pdf_mpt": [[100_000, 500_000], [130_000, 500_000], [130_000, 512_000], [100_000, 512_000]],
            },
            {
                "kind": "word",
                "profile": "prepared",
                "text": "600",
                "pdf_mpt": [[140_000, 501_000], [170_000, 501_000], [170_000, 513_000], [140_000, 513_000]],
            },
            {
                "kind": "word",
                "profile": "prepared",
                "text": "10",
                "pdf_mpt": [[290_000, 20_000], [310_000, 20_000], [310_000, 32_000], [290_000, 32_000]],
            },
            {"kind": "line", "profile": "prepared", "block": 1, "paragraph": 1, "words": [2]},
            {"kind": "line", "profile": "prepared", "block": 2, "paragraph": 1, "words": [3]},
            {"kind": "line", "profile": "prepared", "block": 3, "paragraph": 1, "words": [4]},
        ]
        blocks = assemble_pdf_page_blocks(rows, page_no=1, w_mpt=600_000, h_mpt=800_000)
        self.assertEqual(blocks[0]["text"], "120 600")
        fn = next(b for b in blocks if b["role"] == "footnote")
        self.assertEqual(fn["text"], "10")
        self.assertEqual(fn["criticality"], "context")

    def test_deduplicate_tile_words_sorts_tall_digits_by_x0_not_y0(self) -> None:
        words = [
            {
                "text": "40",
                "block": 1,
                "paragraph": 1,
                "line": 1,
                "confidence": 95.0,
                "quad": [[100, 8], [130, 8], [130, 26], [100, 26]],
            },
            {
                "text": "диаметр",
                "block": 1,
                "paragraph": 1,
                "line": 1,
                "confidence": 94.0,
                "quad": [[10, 12], [90, 12], [90, 26], [10, 26]],
            },
        ]
        kept = deduplicate_tile_words(words)
        self.assertEqual([w["text"] for w in kept], ["диаметр", "40"])

    def test_score_grid_edges_preserves_strong_cv_rule_with_grazing_token(self) -> None:
        x_axes = [0.0, 100.0, 200.0]
        y_axes = [0.0, 50.0, 100.0]
        # Padded token box slightly crosses the interior vertical line x=100.
        grazing = [Token(1, (85.0, 10.0, 115.0, 40.0), "1234")]
        cv_h = [[0.95, 0.95], [0.90, 0.90], [0.95, 0.95]]
        # Strong CV evidence must satisfy the >= 0.93 cap threshold in milp_tiling.py.
        cv_v = [[0.95, 0.95, 0.95], [0.95, 0.95, 0.95]]
        h_s, v_s = score_grid_edges(x_axes, y_axes, cv_h_probs=cv_h, cv_v_probs=cv_v, tokens=grazing)
        self.assertGreater(v_s[0][0], 0.0)
        res = solve_rectangular_tiling(h_s, v_s)
        self.assertEqual(len(res.rectangles), 4)

        # Missing/weak line (pc=0.10) still merges cleanly.
        cv_h_weak = [[0.95, 0.95], [0.10, 0.10], [0.95, 0.95]]
        h_sw, v_sw = score_grid_edges(x_axes, y_axes, cv_h_probs=cv_h_weak, cv_v_probs=cv_v, tokens=())
        self.assertLess(h_sw[0][0], 0.0)
        res_w = solve_rectangular_tiling(h_sw, v_sw)
        self.assertEqual(len(res_w.rectangles), 2)

    def test_sparse_psm_fallback_rejects_low_conf_noise(self) -> None:
        im = Image.new("RGB", (400, 300), (255, 255, 255))
        draw = ImageDraw.Draw(im)
        draw.text((40, 40), "1 4 13 52", fill=(20, 20, 20))
        meta = {
            "page": 1,
            "geometry": {"object": [1, 0], "rotate": 0, "media": [0, 0, 400, 300], "crop": [0, 0, 400, 300], "unit": 1},
            "native": {"visible": "", "hidden": "", "glyphs": []},
            "raster": [],
            "operators": {},
        }
        psm3_words = [
            {
                "text": "13",
                "confidence": 92.0,
                "block": 1,
                "paragraph": 1,
                "line": 1,
                "quad": [[10, 10], [30, 10], [30, 28], [10, 28]],
            },
            {
                "text": "52",
                "confidence": 91.0,
                "block": 1,
                "paragraph": 1,
                "line": 1,
                "quad": [[40, 10], [60, 10], [60, 28], [40, 28]],
            },
        ]
        psm6_noise = [
            {
                "text": "УУУУУУ",
                "confidence": 28.0,
                "block": 1,
                "paragraph": 1,
                "line": 1,
                "quad": [[10, 10], [60, 10], [60, 28], [10, 28]],
            },
        ]

        def _fake_tess(_img, _dpi, psm=3, paragraphs=False):
            del paragraphs
            return psm3_words if psm == 3 else psm6_noise

        with (
            patch.object(ocr_page.worker, "rasterize", return_value=im),
            patch.object(ocr_page.worker, "tesseract", side_effect=_fake_tess),
        ):
            res = ocr_page.read("dummy.pdf", 1, "prepared", preview=(meta, im))
        self.assertEqual([w["text"] for w in res["words"]], ["13", "52"])

    def test_strip_cell_borders_and_edge_bleed(self) -> None:
        im = Image.new("L", (120, 40), 255)
        draw = ImageDraw.Draw(im)
        # Draw all 4 own borders + interior digit stroke.
        draw.line((0, 0, 0, 39), fill=20, width=2)
        draw.line((119, 0, 119, 39), fill=20, width=2)
        draw.line((0, 0, 119, 0), fill=20, width=2)
        draw.line((0, 39, 119, 39), fill=20, width=2)
        draw.rectangle((45, 12, 70, 28), fill=25)
        self.assertTrue(cell_clean.has_edge_ink_bleed(im, (0, 0, 120, 40)))
        cleaned, flags = cell_clean.strip_cell_borders(im)
        self.assertTrue(all(flags.values()))
        # Border columns/rows cleared to white, interior ink preserved.
        self.assertEqual(cleaned.getpixel((0, 20)), 255)
        self.assertEqual(cleaned.getpixel((119, 20)), 255)
        self.assertEqual(cleaned.getpixel((60, 20)), 25)
        self.assertTrue(cell_clean.is_single_text_line(cleaned))

    def test_extract_cell_reading_prefers_clean_retry_over_border_noise(self) -> None:
        row_pipe = {
            "readings": {
                "prepared": {"text": "49|", "words": [1]},
                "cell_line": {"text": "49", "words": [2]},
            },
            "attempts": {"cell_line": {"status": "read"}},
        }
        self.assertEqual(extract_cell_reading(row_pipe)[0], "49")
        row_fake1 = {
            "readings": {
                "prepared": {"text": "5 780,561", "words": [1]},
                "cell_line": {"text": "5 780,56", "words": [2]},
            },
            "attempts": {"cell_line": {"status": "read"}},
        }
        self.assertEqual(extract_cell_reading(row_fake1)[0], "5 780,56")
        row_comma = {
            "readings": {
                "prepared": {"text": "115", "words": [1]},
                "cell_line": {"text": "1,15", "words": [2]},
            },
            "attempts": {"cell_line": {"status": "read"}},
        }
        self.assertEqual(extract_cell_reading(row_comma)[0], "1,15")
        # Long prose must NOT be replaced by a truncated retry.
        row_prose = {
            "readings": {
                "prepared": {"text": "Длинный текст описания работ без рамок", "words": [1]},
                "cell_line": {"text": "Длинный", "words": [2]},
            },
            "attempts": {"cell_line": {"status": "read"}},
        }
        self.assertEqual(extract_cell_reading(row_prose)[0], "Длинный текст описания работ без рамок")

    def test_sparse_psm6_recovers_full_lines_and_symmetric_zero_prior(self) -> None:
        im = Image.new("RGB", (400, 300), (255, 255, 255))
        draw = ImageDraw.Draw(im)
        draw.text((40, 40), "1. 2 3 12 120 600", fill=(20, 20, 20))
        meta = {
            "page": 1,
            "geometry": {"object": [1, 0], "rotate": 0, "media": [0, 0, 400, 300], "crop": [0, 0, 400, 300], "unit": 1},
            "native": {"visible": "", "hidden": "", "glyphs": []},
            "raster": [],
            "operators": {},
        }
        psm3_sparse = [
            {
                "text": "12",
                "confidence": 96.0,
                "block": 1,
                "paragraph": 1,
                "line": 1,
                "quad": [[10, 10], [30, 10], [30, 28], [10, 28]],
            },
        ]
        psm6_full = [
            {
                "text": "1",
                "confidence": 85.0,
                "block": 1,
                "paragraph": 1,
                "line": 1,
                "quad": [[10, 10], [20, 10], [20, 28], [10, 28]],
            },
            {
                "text": "120",
                "confidence": 80.0,
                "block": 1,
                "paragraph": 1,
                "line": 1,
                "quad": [[30, 10], [60, 10], [60, 28], [30, 28]],
            },
            {
                "text": "600",
                "confidence": 79.0,
                "block": 1,
                "paragraph": 1,
                "line": 1,
                "quad": [[70, 10], [100, 10], [100, 28], [70, 28]],
            },
        ]

        def _fake_tess(_img, _dpi, psm=3, paragraphs=False):
            del paragraphs
            if psm == 3:
                return psm3_sparse
            if psm == 6:
                return psm6_full
            return []

        with (
            patch.object(ocr_page.worker, "rasterize", return_value=im),
            patch.object(ocr_page.worker, "tesseract", side_effect=_fake_tess),
        ):
            res = ocr_page.read("dummy.pdf", 1, "prepared", preview=(meta, im))
        self.assertEqual([w["text"] for w in res["words"]], ["1", "120", "600"])

        # Symmetric sparse glyphs (mass <= 12) return upright 0°-prior instead of None.
        sym_words = [
            {"text": "1.", "confidence": 90.0, "quad": [[10, 10], [25, 10], [25, 22], [10, 22]]},
            {"text": "1:50", "confidence": 92.0, "quad": [[40, 10], [70, 10], [70, 22], [40, 22]]},
        ]
        with patch.object(ocr_page.worker, "tesseract", return_value=sym_words):
            probs = ocr_page._probe_vertical_orientation(im.convert("L"))
        self.assertIsNotNone(probs)
        self.assertGreater(probs[0], 0.7)

    def test_tilted_vertical_and_band_header_probes(self) -> None:
        w, h = 400, 300
        im = Image.new("L", (w, h), 255)
        draw = ImageDraw.Draw(im)
        # Draw 4 vertical lines tilted by ~0.85 deg (slope=0.015).
        y_top, y_bot = 30, 270
        y_mid = 0.5 * (y_top + y_bot)
        for x0 in (40, 140, 240, 340):
            draw.line(
                (x0 + 0.015 * (y_top - y_mid), y_top, x0 + 0.015 * (y_bot - y_mid), y_bot),
                fill=0,
                width=2,
            )
        raw = bytes(0 if p < 128 else 255 for p in im.tobytes())
        slope, cols = cv_probes.probe_tilted_vertical_axes(raw, w, h, [30.0, 270.0], [40.0, 340.0], tol=4.0)
        self.assertGreater(slope, 0.0)
        self.assertGreaterEqual(len(cols), 4)

        # Short header-only vertical dividers spanning row 0 only (y=30..70).
        im2 = Image.new("L", (400, 260), 255)
        d2 = ImageDraw.Draw(im2)
        for y in (30, 70, 230):
            d2.line((20, y, 380, y), fill=0, width=2)
        for x in (20, 100, 180, 260, 380):
            d2.line((x, 30, x, 70), fill=0, width=2)
        raw2 = bytes(0 if p < 128 else 255 for p in im2.tobytes())
        band_xs = cv_probes.probe_band_vertical_axes(raw2, 400, 260, [30.0, 70.0, 230.0], [20.0, 380.0], tol=4.0)
        self.assertGreaterEqual(len(band_xs), 5)

    def test_stacked_table_split_and_cad_filter(self) -> None:
        xs = [0, 100, 200, 300, 400, 500, 600]
        ys = [0, 30, 60, 120, 150, 180]
        hp = [[0.9] * 6 for _ in range(6)]
        vp = [
            [0.9] * 7,
            [0.9] * 7,
            [0.0] * 7,  # white gap between row 2 and row 3
            [0.9] * 7,
            [0.9] * 7,
        ]
        chunks = ruled_filters.split_stacked_tables(xs, ys, hp, vp, [], tol=4.0)
        self.assertEqual(len(chunks), 2)
        self.assertEqual(chunks[0][1], [0, 30, 60])
        self.assertEqual(chunks[1][1], [120, 150, 180])

        # CAD floor-plan: 12+ sparse cells with heavy non-grid non-text diagonal strokes.
        cad_im = Image.new("L", (620, 320), 255)
        cd = ImageDraw.Draw(cad_im)
        for x in (10, 110, 210, 310, 410, 510, 610):
            cd.line((x, 10, x, 310), fill=0, width=2)
        for y in (10, 110, 210, 310):
            cd.line((10, y, 610, y), fill=0, width=2)
        for off in range(0, 200, 18):
            cd.line((25 + off, 25, 225 + off, 295), fill=0, width=2)
        rects = [(r, r + 1, c, c + 1) for r in range(3) for c in range(6)]
        self.assertTrue(
            ruled_filters.is_cad_drawing_region(
                cad_im, [10, 110, 210, 310, 410, 510, 610], [10, 110, 210, 310], rects, []
            )
        )

    def test_monochrome_circular_seal_and_sparse_skew_guard(self) -> None:
        im = Image.new("L", (800, 1000), 255)
        draw = ImageDraw.Draw(im)
        # Draw a crisp monochrome circular stamp with inner ring/text lines.
        draw.ellipse((550, 650, 670, 770), outline=30, width=4)
        draw.ellipse((568, 668, 652, 752), outline=45, width=2)
        draw.line((585, 710, 635, 710), fill=35, width=3)
        # Also draw a straight table grid that must NOT produce false circular stamps.
        for x in (40, 200, 360):
            draw.line((x, 40, x, 400), fill=20, width=2)
        for y in (40, 120, 200, 280, 400):
            draw.line((40, y, 360, y), fill=20, width=2)
        seals = detect_monochrome_circular_seals(im)
        self.assertEqual(len(seals), 1)
        sx0, sy0, sx1, sy1 = seals[0].bbox
        self.assertTrue(520 <= sx0 <= 580 and 620 <= sy0 <= 680)
        self.assertTrue(640 <= sx1 <= 700 and 740 <= sy1 <= 800)

        # Sparse page with a single diagonal slash must NOT trigger extreme >12° deskew.
        sparse = Image.new("L", (400, 300), 255)
        sd = ImageDraw.Draw(sparse)
        sd.line((100, 200, 200, 100), fill=20, width=3)
        sd.text((40, 40), "2 200", fill=20)
        est = estimate_skew(sparse)
        self.assertLessEqual(abs(est.angle_deg), 12.0)


if __name__ == "__main__":
    unittest.main()
