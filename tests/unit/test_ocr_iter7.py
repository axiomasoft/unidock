"""Unit tests for Iteration 7 OCR symbol probes, geometry filters, seals, and upright block assembly."""

from __future__ import annotations

import unittest

from PIL import Image, ImageDraw

from adapters.ocr.detection import filters as ruled_filters
from adapters.ocr.detection.channels import cv_line_probes as cv_probes
from adapters.ocr.detection.channels import cv_morph
from adapters.ocr.detection.filters import passes_table_quality_gate
from adapters.ocr.detection.ink_assign import Token
from adapters.ocr.geometry.color import _extract_seal_boxes, nick_binarize_lines_only
from adapters.ocr.verification import symbol_probes as symbol_probe
from benchmarks.corpus.snapshot_visual_blocks import assemble_pdf_page_blocks
from benchmarks.corpus.snapshot_visual_geom import extract_cell_reading


class Iter7SymbolAndGeometryTests(unittest.TestCase):
    def test_nick_binarize_suppresses_white_paper_noise(self) -> None:
        im = Image.new("L", (160, 80), 248)
        draw = ImageDraw.Draw(im)
        # Subtle bright paper speckles (242..250) must stay white (255).
        for x in range(10, 150, 7):
            draw.point((x, 20), fill=242)
            draw.point((x, 60), fill=244)
        # Crisp dark rule line must become ink (0).
        draw.line((10, 40, 150, 40), fill=40, width=2)
        out = nick_binarize_lines_only(im, window=15, k=-0.15)
        self.assertEqual(out.getpixel((10, 20)), 255)
        self.assertEqual(out.getpixel((17, 60)), 255)
        self.assertEqual(out.getpixel((80, 40)), 0)

    def test_superscript_cc_detection_and_slashed_diameter_geometry(self) -> None:
        # Short unit glyph + raised rightmost small superscript mark.
        im = Image.new("L", (80, 60), 255)
        d = ImageDraw.Draw(im)
        d.rectangle((15, 22, 35, 48), fill=20)
        d.rectangle((38, 12, 48, 22), fill=20)
        found = symbol_probe.find_raised_superscript_comps(im)
        self.assertIsNotNone(found)
        assert found is not None
        self.assertEqual(len(found[0]), 1)

        # Diagonal slashed ring ('Ø') vs vertical-stem symmetric glyph ('ф').
        im_slash = Image.new("L", (60, 60), 255)
        sd = ImageDraw.Draw(im_slash)
        sd.ellipse((15, 16, 41, 44), outline=20, width=3)
        sd.line((14, 46, 43, 13), fill=20, width=3)
        self.assertTrue(symbol_probe.has_slashed_diameter_cc(im_slash))
        self.assertEqual(
            symbol_probe.restore_slashed_diameter(im_slash, "в трубе @20 мм", "в трубе ф20 мм"),
            "в трубе Ø20 мм",
        )

        im_vert = Image.new("L", (60, 60), 255)
        vd = ImageDraw.Draw(im_vert)
        vd.ellipse((15, 20, 41, 40), outline=20, width=3)
        vd.line((28, 12, 28, 48), fill=20, width=3)
        self.assertFalse(symbol_probe.has_slashed_diameter_cc(im_vert))
        self.assertIsNone(symbol_probe.restore_slashed_diameter(im_vert, "в трубе @20 мм", "в трубе ф20 мм"))

    def test_extract_cell_reading_promotes_symbol_retries(self) -> None:
        # Verified engine contract promotes ANY Unicode symbol without hardcoded glyph lists.
        r_sup = {
            "readings": {
                "prepared": {"text": "10?", "words": [1]},
                "cell_symbol": {"text": "10⁴", "words": [1]},
            },
            "attempts": {"cell_symbol": {"status": "read", "verified": True, "conf": 0.98}},
        }
        self.assertEqual(extract_cell_reading(r_sup)[0], "10⁴")

        r_any = {
            "readings": {
                "prepared": {"text": "допуск 0.5", "words": [1]},
                "cell_symbol": {"text": "допуск ±0.5", "words": [1]},
            },
            "attempts": {"cell_symbol": {"status": "read", "verified": True, "conf": 0.97}},
        }
        self.assertEqual(extract_cell_reading(r_any)[0], "допуск ±0.5")

        # Unverified cell_symbol must NOT be blindly promoted even if it contains '²' or 'Ø'.
        r_unverified = {
            "readings": {
                "prepared": {"text": "abc", "words": [1]},
                "cell_symbol": {"text": "abc²", "words": [1]},
            },
            "attempts": {"cell_symbol": {"status": "read"}},
        }
        self.assertEqual(extract_cell_reading(r_unverified)[0], "abc")

        # Universal CTC-confidence 2nd-voice arbiter + expanded superscript map.
        from adapters.ocr.verification.symbol_probes.superscript import _SUP_MAP

        self.assertEqual(_SUP_MAP["4"], "⁴")
        self.assertEqual(_SUP_MAP["−"], "⁻")
        arb_txt, arb_meta = symbol_probe.prefer_eslav_second_voice(
            "x? ±1", "x⁴ ±1", {"mean_confidence": 0.95, "min_margin": 0.72}
        )
        self.assertEqual(arb_txt, "x⁴ ±1")
        self.assertTrue(arb_meta and arb_meta["verified"] is True)
        self.assertEqual(
            symbol_probe.prefer_eslav_second_voice("x? ±1", "x⁴ ±1", {"mean_confidence": 0.75, "min_margin": 0.30}),
            (None, None),
        )

    def test_trim_edges_double_rule_collapse_and_interior_gutter_split(self) -> None:
        xs = [0, 100, 200, 300]
        ys = [0, 40, 80, 120]
        # Rightmost column has weak/missing horizontal rules; bottom row has no verticals.
        hp = [[0.9, 0.9, 0.1], [0.9, 0.9, 0.1], [0.9, 0.9, 0.1], [0.9, 0.9, 0.1]]
        vp = [[0.9, 0.9, 0.9, 0.1], [0.9, 0.9, 0.9, 0.1], [0.1, 0.0, 0.0, 0.0]]
        tx, ty, thp, tvp = ruled_filters.trim_table_edges(xs, ys, hp, vp, [])
        self.assertEqual(tx, [0, 100, 200])
        self.assertEqual(ty, [0, 40, 80])
        self.assertEqual(len(thp), 3)
        self.assertEqual(len(tvp), 2)

        # Double-rule empty separator row (height 12 vs median 50) collapses cleanly.
        dys = [0, 50, 62, 112, 162, 212]
        dhp = [[0.95, 0.95] for _ in range(6)]
        dvp = [[0.95, 0.95, 0.95] for _ in range(5)]
        _, cy, chp, cvp = ruled_filters.collapse_double_rule_rows([0, 100, 200], dys, dhp, dvp, [])
        self.assertEqual(len(cy), 5)
        self.assertEqual(len(chp), 5)
        self.assertEqual(len(cvp), 4)

        # Interior-gutter split with outer frame lines intact.
        sxs = [0, 80, 160, 240, 320, 400]
        sys_ = [0, 40, 80, 120, 160, 200, 240, 280]
        shp = [[0.9] * 5 for _ in range(8)]
        svp = [
            [0.9] * 6,
            [0.9] * 6,
            [0.9] * 6,
            [0.95, 0.0, 0.0, 0.0, 0.0, 0.95],  # empty divider-free gutter
            [0.9] * 6,
            [0.9] * 6,
            [0.9] * 6,
        ]
        chunks = ruled_filters.split_stacked_tables(sxs, sys_, shp, svp, [], tol=4.0, tokens=[])
        self.assertEqual(len(chunks), 2)
        self.assertEqual(chunks[0][1], [0, 40, 80, 120])
        self.assertEqual(chunks[1][1], [160, 200, 240, 280])

        # Merged-footer section (below_ratio < 0.70) must NOT be falsely split.
        svp_footer = [
            [0.9] * 6,
            [0.9] * 6,
            [0.9] * 6,
            [0.95, 0.0, 0.0, 0.0, 0.0, 0.95],
            [0.95, 0.0, 0.9, 0.0, 0.0, 0.95],
            [0.95, 0.0, 0.9, 0.0, 0.0, 0.95],
            [0.95, 0.0, 0.0, 0.0, 0.0, 0.95],
        ]
        self.assertEqual(len(ruled_filters.split_stacked_tables(sxs, sys_, shp, svp_footer, [], tol=4.0, tokens=[])), 1)

    def test_stacked_split_rejects_merged_subtotal_above_and_low_below_ratio(self) -> None:
        # 13 vertical walls: merged subtotal row at r-1 (only 2/13 strong) even though r-2 has 13/13 walls.
        sxs = [i * 50 for i in range(13)]
        sys_ = [i * 40 for i in range(9)]
        shp = [[0.9] * 12 for _ in range(9)]
        svp_subtotal = [
            [0.9] * 13,
            [0.9] * 13,
            [0.9] * 13,  # r-2 strong
            [0.95] + [0.0] * 11 + [0.95],  # r-1 merged subtotal (2/13 < 0.70)
            [0.95] + [0.0] * 11 + [0.95],  # r blank gutter
            [0.9] * 13,
            [0.9] * 13,
            [0.9] * 13,
        ]
        tok_subtotal = [Token(1, (100.0, 130.0, 260.0, 150.0), "Subtotal")]
        self.assertEqual(
            len(ruled_filters.split_stacked_tables(sxs, sys_, shp, svp_subtotal, [], tol=4.0, tokens=tok_subtotal)), 1
        )

        # Below row ratio 8/13 (~0.615) is < 0.70 -> must NOT split.
        svp_low_below = [
            [0.9] * 13,
            [0.9] * 13,
            [0.9] * 13,
            [0.95] + [0.0] * 11 + [0.95],  # r blank gutter
            [0.9] * 8 + [0.0] * 5,
            [0.9] * 8 + [0.0] * 5,
            [0.9] * 13,
            [0.9] * 13,
        ]
        self.assertEqual(
            len(ruled_filters.split_stacked_tables(sxs, sys_, shp, svp_low_below, [], tol=4.0, tokens=[])), 1
        )

    def test_probe_band_vertical_axes_rejects_phantom_axis_in_35pct_gap(self) -> None:
        from adapters.ocr.detection.channels.cv_lines import probe_band_vertical_axes

        # 10-row table spanning x=[0..1000] with a 35% wide column gap [300..650].
        w, h = 1020, 440
        raw = bytearray([255] * (w * h))
        # Outer and interior table rules spanning full height y=[20..420].
        xs = [20.0, 120.0, 300.0, 650.0, 820.0, 980.0]
        ys = [float(20 + r * 40) for r in range(11)]
        for x in xs:
            ix = int(x)
            for y in range(20, 420):
                raw[y * w + ix] = 0
        # Short 1-row vertical stroke at x=475 (header glyph noise) that cuts body tokens below.
        for y in range(20, 100):
            raw[y * w + 475] = 0
        toks = [
            Token(i + 1, (380.0, ys[r] + 8.0, 560.0, ys[r] + 30.0), "81,25*2+14") for i, r in enumerate(range(2, 10))
        ]
        got = probe_band_vertical_axes(bytes(raw), w, h, ys, xs, tol=3.5, tokens=toks)
        self.assertEqual(got, xs)

    def test_one_row_strip_gate_and_cad_filter_strengthening(self) -> None:
        xs = [0, 100, 200, 300, 400]
        ys = [0, 40]
        rects = [(0, 1, c, c + 1) for c in range(4)]
        toks = [Token(1, (10, 10, 50, 30), "A"), Token(2, (110, 10, 150, 30), "B")]
        # Only 2 populated cells on 1-row strip -> rejected.
        self.assertFalse(passes_table_quality_gate(rects, xs, ys, toks, v_probs=[[0.9, 0.9, 0.9, 0.9, 0.9]]))
        # Weak interior vertical walls on 1-row strip -> rejected.
        toks3 = [*toks, Token(3, (210, 10, 250, 30), "C")]
        self.assertFalse(passes_table_quality_gate(rects, xs, ys, toks3, v_probs=[[0.9, 0.2, 0.2, 0.2, 0.9]]))
        self.assertTrue(passes_table_quality_gate(rects, xs, ys, toks3, v_probs=[[0.9, 0.9, 0.9, 0.9, 0.9]]))

        # Sparse CAD drawing with ~40% noisy symbol cells + heavy non-grid graphic ink.
        cad_im = Image.new("L", (620, 320), 255)
        cd = ImageDraw.Draw(cad_im)
        for x in (10, 110, 210, 310, 410, 510, 610):
            cd.line((x, 10, x, 310), fill=0, width=2)
        for y in (10, 110, 210, 310):
            cd.line((10, y, 610, y), fill=0, width=2)
        for off in range(0, 220, 16):
            cd.line((25 + off, 25, 225 + off, 295), fill=0, width=2)
        cad_rects = [(r, r + 1, c, c + 1) for r in range(3) for c in range(6)]
        cad_toks = [
            Token(i, (15 + (i % 6) * 100, 15 + (i // 6) * 100, 45 + (i % 6) * 100, 35 + (i // 6) * 100), "|[")
            for i in range(8)
        ]
        self.assertTrue(
            ruled_filters.is_cad_drawing_region(
                cad_im, [10, 110, 210, 310, 410, 510, 610], [10, 110, 210, 310], cad_rects, cad_toks
            )
        )

    def test_seal_filter_rejects_sparse_cursive_signature(self) -> None:
        w, h = 1000, 1200
        mask = bytearray(w * h)
        # Sparse single-connected-stroke cursive loop (like a blue pen signature).
        sig_im = Image.new("L", (w, h), 0)
        sd = ImageDraw.Draw(sig_im)
        sd.arc((100, 200, 260, 360), 0, 340, fill=1, width=3)
        sd.line((110, 280, 255, 260), fill=1, width=3)
        sd.line((140, 240, 210, 330), fill=1, width=3)
        mask_sig = sig_im.tobytes()
        self.assertEqual(_extract_seal_boxes(mask_sig, w, h), ())

        # Solid/dense stamp keeps passing.
        for y in range(200, 300):
            row = y * w
            for x in range(700, 800):
                mask[row + x] = 1
        seals = _extract_seal_boxes(bytes(mask), w, h)
        self.assertEqual(len(seals), 1)

    def test_assemble_pdf_page_blocks_upright_reading_order_for_270_cw(self) -> None:
        # Page visually 600x800, text rotated 90° CCW (correction=270):
        # "FirstLine" lies at visual x=500..520 (top in upright reading space).
        # "SecondLine" lies at visual x=470..490 (below FirstLine in upright reading space).
        # PDF Y-up coords: y_vis = 800 - y_pdf.
        rows = [
            {
                "kind": "region",
                "crop": ["0", "0", "600", "800"],
                "unit": "1",
                "rotate": 0,
                "profiles": {"prepared": {"correction": 270}},
                "gaps": [],
            },
            {
                "kind": "word",
                "profile": "prepared",
                "text": "FirstLine",
                "pdf_mpt": [[500_000, 200_000], [520_000, 200_000], [520_000, 700_000], [500_000, 700_000]],
            },
            {
                "kind": "word",
                "profile": "prepared",
                "text": "SecondLine",
                "pdf_mpt": [[470_000, 200_000], [490_000, 200_000], [490_000, 700_000], [470_000, 700_000]],
            },
            {"kind": "line", "profile": "prepared", "block": 1, "paragraph": 1, "words": [2]},
            {"kind": "line", "profile": "prepared", "block": 2, "paragraph": 1, "words": [3]},
        ]
        blocks = assemble_pdf_page_blocks(rows, page_no=1, w_mpt=600_000, h_mpt=800_000)
        # Neither long vertical-on-page line was falsely dropped by thickness check.
        self.assertEqual(len(blocks), 1)
        self.assertEqual(blocks[0]["text"], "FirstLine\nSecondLine")

    def test_detect_axis_candidates_recovers_thick_opened_rule(self) -> None:
        w, h = 200, 120
        raw = bytearray([255] * (w * h))
        closed = bytearray([255] * (w * h))
        # Moderately thick tilted vertical-oriented rule (r_cnt=100=0.50*w, below 0.65*w solid gate)
        # with ±4..6 shoulders giving ratio ~1.67 (between 1.50x and 2.0x sharp gate) and clean ±8..10 margin.
        for y in range(58, 63):
            raw[y * w + 50 : y * w + 150] = b"\x00" * 100
            closed[y * w + 50 : y * w + 150] = b"\x00" * 100
        for y in (52, 53, 54, 55, 56, 57, 63, 64, 65, 66, 67, 68):
            raw[y * w + 50 : y * w + 110] = b"\x00" * 60
        axes_v = cv_morph._detect_axis_candidates(
            bytes(raw), bytes(closed), w, h, "V", min_coverage=0.14, tol=4.0, max_axes=16
        )
        self.assertEqual(len(axes_v), 1)
        self.assertTrue(57.0 <= axes_v[0] <= 63.0)
        axes_h = cv_morph._detect_axis_candidates(
            bytes(raw), bytes(closed), w, h, "H", min_coverage=0.14, tol=4.0, max_axes=16
        )
        self.assertEqual(axes_h, [])

    def test_cad_filter_rejects_11_rect_plan_with_giant_garbage_box(self) -> None:
        w, h = 620, 220
        cad_im = Image.new("L", (w, h), 255)
        cd = ImageDraw.Draw(cad_im)
        xs = [10, 110, 210, 310, 410, 510, 610]
        ys = [10, 110, 210]
        for x in xs:
            cd.line((x, 10, x, 210), fill=0, width=2)
        for y in ys:
            cd.line((10, y, 610, y), fill=0, width=2)
        for off in range(0, 360, 18):
            cd.line((25 + off, 25, 195 + off, 195), fill=0, width=2)
        # 11 rects (spanning one merged cell in row 0 -> 5 + 6).
        rects = [(0, 1, 0, 2), (0, 1, 2, 3), (0, 1, 3, 4), (0, 1, 4, 5), (0, 1, 5, 6)]
        rects += [(1, 2, c, c + 1) for c in range(6)]
        # Giant garbage OCR box covering >25% of table area must NOT mask CAD ink.
        toks = [Token(1, (15, 15, 580, 195), "| ° [] — ?")]
        self.assertTrue(ruled_filters.is_cad_drawing_region(cad_im, xs, ys, rects, toks))

        # Dense real table with clean alphanumeric words is preserved.
        real_im = Image.new("L", (w, h), 255)
        rd = ImageDraw.Draw(real_im)
        for x in xs:
            rd.line((x, 10, x, 210), fill=0, width=2)
        for y in ys:
            rd.line((10, y, 610, y), fill=0, width=2)
        real_toks = [
            Token(i + 1, (xs[c0] + 8, ys[r0] + 20, xs[c1] - 8, ys[r1] - 20), f"VAL{i + 10}")
            for i, (r0, r1, c0, c1) in enumerate(rects)
        ]
        self.assertFalse(ruled_filters.is_cad_drawing_region(real_im, xs, ys, rects, real_toks))

    def test_probe_band_vertical_axes_keeps_razor_solid_divider_over_wide_token(self) -> None:
        w, h = 400, 100
        im = Image.new("L", (w, h), 255)
        d = ImageDraw.Draw(im)
        for x in (20, 120, 220, 320, 380):
            d.line((x, 20, x, 80), fill=0, width=2)
        # Wide overlapping token box across x=120..220; solid continuous dividers survive.
        toks = [Token(1, (100, 35, 250, 65), "wide header")]
        cols = cv_probes.probe_band_vertical_axes(
            im.tobytes(), w, h, [20.0, 50.0, 80.0], [20.0, 380.0], tol=4.0, tokens=toks
        )
        for expected in (120.0, 220.0, 320.0):
            self.assertTrue(any(abs(c - expected) <= 4.0 for c in cols), f"missing {expected} in {cols}")


if __name__ == "__main__":
    unittest.main()
