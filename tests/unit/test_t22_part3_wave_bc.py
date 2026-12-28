"""Neutral unit tests for T22 Part 3 Wave B and Wave C improvements."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from PIL import Image

from adapters.ocr.detection.config import StackedSplitPolicy
from adapters.ocr.detection.filters.stacked_split import split_stacked_tables
from adapters.ocr.detection.milp.milp_tiling import (
    DEFAULT_GAMMA_CONT,
    score_grid_edges,
    solve_rectangular_tiling,
)
from adapters.ocr.geometry import page_orient
from adapters.ocr.geometry.config import OrientationProbePolicy
from adapters.ocr.service import page_prep


class TestWaveBMilpAndStackedSplit(unittest.TestCase):
    def test_milp_continuity_merges_absent_banner_and_bridges_faint_wall(self) -> None:
        self.assertLess(DEFAULT_GAMMA_CONT, 0.6)
        xs = [0.0, 100.0, 200.0, 300.0, 400.0]
        ys = [0.0, 40.0, 80.0, 120.0, 160.0, 200.0]
        h_probs = [[0.98] * 4 for _ in range(6)]
        # Row 2 has absent interior vertical walls (banner row); others are strong walls.
        v_probs = [
            [0.98, 0.98, 0.98, 0.98, 0.98],
            [0.98, 0.98, 0.98, 0.98, 0.98],
            [0.98, 0.05, 0.05, 0.05, 0.98],
            [0.98, 0.98, 0.98, 0.98, 0.98],
            [0.98, 0.98, 0.98, 0.98, 0.98],
        ]
        h_s, v_s = score_grid_edges(xs, ys, cv_h_probs=h_probs, cv_v_probs=v_probs)
        tiling = solve_rectangular_tiling(h_s, v_s)
        banner = [r for r in tiling.rectangles if r[0] == 2 and r[1] == 3]
        self.assertEqual(banner, [(2, 3, 0, 4)])

        # Faint broken wall (0.30) sandwiched between strong walls bridges under HiGHS MILP.
        v_probs_faint = [list(row) for row in v_probs]
        v_probs_faint[2] = [0.98, 0.30, 0.30, 0.30, 0.98]
        hs2, vs2 = score_grid_edges(xs, ys, cv_h_probs=h_probs, cv_v_probs=v_probs_faint)
        tiling2 = solve_rectangular_tiling(hs2, vs2)
        if tiling2.backend == "highs":
            row2 = [r for r in tiling2.rectangles if r[0] == 2 and r[1] == 3]
            self.assertEqual(len(row2), 4)
        else:
            # Pure-Python DCEL fallback bridges stronger partial walls (0.55) without HiGHS.
            v_probs_faint[2] = [0.98, 0.55, 0.55, 0.55, 0.98]
            hs3, vs3 = score_grid_edges(xs, ys, cv_h_probs=h_probs, cv_v_probs=v_probs_faint)
            tiling3 = solve_rectangular_tiling(hs3, vs3)
            self.assertEqual(len([r for r in tiling3.rectangles if r[0] == 2 and r[1] == 3]), 4)

    def test_split_stacked_distinct_topology_banner(self) -> None:
        xs = [0, 100, 200, 300, 400, 500, 600, 700, 800]
        # 3 top rows (2 cols), 1 tall banner (h=90 vs med_h=30), 4 bottom rows (8 cols).
        ys = [0, 30, 60, 90, 180, 210, 240, 270, 300]
        h_probs = [[0.95] * 8 for _ in range(len(ys))]
        v_probs = [
            [0.98, 0.05, 0.98, 0.05, 0.05, 0.05, 0.05, 0.05, 0.98],
            [0.98, 0.05, 0.98, 0.05, 0.05, 0.05, 0.05, 0.05, 0.98],
            [0.98, 0.05, 0.98, 0.05, 0.05, 0.05, 0.05, 0.05, 0.98],
            [0.98, 0.02, 0.02, 0.02, 0.02, 0.02, 0.02, 0.02, 0.98],
            [0.98, 0.98, 0.98, 0.98, 0.98, 0.98, 0.98, 0.98, 0.98],
            [0.98, 0.98, 0.98, 0.98, 0.98, 0.98, 0.98, 0.98, 0.98],
            [0.98, 0.98, 0.98, 0.98, 0.98, 0.98, 0.98, 0.98, 0.98],
            [0.98, 0.98, 0.98, 0.98, 0.98, 0.98, 0.98, 0.98, 0.98],
        ]
        chunks = split_stacked_tables(xs, ys, h_probs, v_probs, [], tol=4.0, policy=StackedSplitPolicy())
        self.assertEqual(len(chunks), 2)
        self.assertEqual(chunks[0][1], [0, 30, 60, 90])
        self.assertEqual(chunks[1][1], [180, 210, 240, 270, 300])

        # Negative: uniform 8-col table with a single-row section banner must NOT split.
        ys_same = [0, 30, 60, 90, 120, 150, 180, 210, 240]
        v_same = [[0.98] * 9 for _ in range(8)]
        v_same[3] = [0.98, 0.02, 0.02, 0.02, 0.02, 0.02, 0.02, 0.02, 0.98]
        # Give banner a token so empty-gutter check does not fire either.
        tok = (1, (100.0, 95.0, 200.0, 115.0), "SectionBanner")
        same_chunks = split_stacked_tables(
            xs, ys_same, h_probs, v_same, [], tol=4.0, tokens=[tok], policy=StackedSplitPolicy()
        )
        self.assertEqual(len(same_chunks), 1)


class TestWaveCSpeedOptimizations(unittest.TestCase):
    def test_orientation_probe_policy_resizes_preview(self) -> None:
        img = Image.new("L", (2200, 3000), 255)
        seen_sizes: list[tuple[int, int]] = []
        seen_dpis: list[int] = []

        def fake_tess(im: Image.Image, dpi: int, psm: int = 6):
            del psm
            seen_sizes.append(im.size)
            seen_dpis.append(dpi)
            return [{"text": "Sample", "confidence": 90.0, "quad": [[0, 0], [80, 0], [80, 20], [0, 20]]}]

        pol = OrientationProbePolicy(preview_max_dim=1600, preview_dpi=150)
        with patch.object(page_orient.worker, "tesseract", side_effect=fake_tess):
            page_orient._probe_vertical_orientation(img, policy=pol)
        self.assertTrue(seen_sizes)
        self.assertTrue(all(max(sz) <= 1600 for sz in seen_sizes))
        self.assertTrue(all(d == 150 for d in seen_dpis))

    def test_prepare_page_raster_skips_second_remap_when_q_eff_zero(self) -> None:
        raw = Image.new("RGB", (200, 200), (250, 250, 250))
        from PIL import ImageDraw

        draw = ImageDraw.Draw(raw)
        for y in range(20, 180, 20):
            draw.line((10, y, 190, y), fill=(20, 20, 20), width=2)
        meta = {
            "page": 1,
            "geometry": {"object": [1, 0], "rotate": 0, "media": [0, 0, 200, 200], "crop": [0, 0, 200, 200], "unit": 1},
            "native": {"visible": "", "hidden": "", "glyphs": []},
            "raster": [],
            "operators": {},
        }
        with patch.object(page_prep, "fused_remap_single_pass", wraps=page_prep.fused_remap_single_pass) as mock_remap:
            prep, early = page_prep.prepare_page_raster("dummy.pdf", 1, "ocr", preview=(meta, raw))
        self.assertIsNone(early)
        self.assertIsNotNone(prep)
        assert prep is not None
        self.assertEqual(prep.q_eff, 0)
        self.assertEqual(mock_remap.call_count, 0)
        self.assertIs(prep.rectified, prep.deskewed)


if __name__ == "__main__":
    unittest.main()
