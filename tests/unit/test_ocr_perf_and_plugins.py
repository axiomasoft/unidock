"""Unit tests for vectorized raster kernels, stat-keyed SHA caching, single-pass observe, and plugins."""

from __future__ import annotations

import hashlib
import os
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw

from adapters.common import cc
from adapters.ocr.detection.channels.registry import ChannelDetectionInput, ChannelEvidence, default_channel_registry
from adapters.ocr.detection.ink_assign import Token
from adapters.ocr.detection.table_orchestrator import TableDetectionOrchestrator
from adapters.ocr.engines import tess_profile
from adapters.ocr.geometry import affine, color
from adapters.ocr.geometry.tiling import deduplicate_tile_words
from adapters.ocr.service import page_pipeline, page_prep
from ops.scratch import Scratch


def _sample_stamped_rgb() -> Image.Image:
    im = Image.new("RGB", (96, 64), (248, 246, 242))
    draw = ImageDraw.Draw(im)
    draw.rectangle((6, 6, 90, 58), outline=(20, 20, 20), width=2)
    draw.line((6, 32, 90, 32), fill=(30, 30, 30), width=1)
    # Red stamp + dark-blue stamp triggering both MaxRGB and NMF branches.
    draw.ellipse((14, 10, 44, 40), outline=(215, 25, 25), width=3)
    draw.ellipse((48, 14, 82, 48), fill=(18, 30, 120), outline=(10, 20, 95), width=2)
    draw.rectangle((22, 20, 72, 26), fill=(15, 15, 15))
    return im


class VectorizedKernelParityTests(unittest.TestCase):
    def test_color_branch_ab_and_nick_vectorized_matches_python_reference(self) -> None:
        im = _sample_stamped_rgb()
        ba_np = color.run_branch_a(im)
        bb_np = color.run_branch_b(im, ba_np)
        nick_np = color.nick_binarize_lines_only(bb_np.ocr_gray, window=15, k=-0.15)

        with patch.object(color, "_np", None):
            ba_py = color.run_branch_a(im)
            bb_py = color.run_branch_b(im, ba_py)
            nick_py = color.nick_binarize_lines_only(bb_py.ocr_gray, window=15, k=-0.15)

        self.assertEqual(ba_np.mask_bytes, ba_py.mask_bytes)
        self.assertAlmostEqual(ba_np.chromatic_mask_ratio, ba_py.chromatic_mask_ratio, places=9)
        self.assertEqual(bb_np.stamp_suppressed, bb_py.stamp_suppressed)
        self.assertEqual(bb_np.nmf_applied, bb_py.nmf_applied)
        self.assertEqual(bb_np.ocr_gray.tobytes(), bb_py.ocr_gray.tobytes())
        self.assertEqual(nick_np.tobytes(), nick_py.tobytes())

    def test_cc_morph_and_transpose_vectorized_matches_python_reference(self) -> None:
        w, h = 83, 41
        buf = bytearray([255] * (w * h))
        for y in range(h):
            for x in range(w):
                if (x * 7 + y * 13) % 11 == 0 or (y == 10 and x % 5 != 0) or (y == 20 and 10 <= x <= 40):
                    buf[y * w + x] = 0
        raw = bytes(buf)

        t_np = cc.transpose_bytes(raw, w, h)
        with patch.object(cc, "_np", None):
            t_py = cc.transpose_bytes(raw, w, h)
        self.assertEqual(t_np, t_py)

        for k in (2, 5, 6, 7, 11, 15):
            c_np = cc.morph_close_1d_horizontal(raw, w, h, k=k)
            o_np = cc.morph_open_1d_horizontal(raw, w, h, k_open=k)
            with patch.object(cc, "_np", None):
                c_py = cc.morph_close_1d_horizontal(raw, w, h, k=k)
                o_py = cc.morph_open_1d_horizontal(raw, w, h, k_open=k)
            self.assertEqual(c_np, c_py, f"close mismatch for k={k}")
            self.assertEqual(o_np, o_py, f"open mismatch for k={k}")


class StatCachingAndSinglePassTests(unittest.TestCase):
    def test_tess_profile_verify_caches_by_stat_and_detects_tampering(self) -> None:
        with Scratch() as tmp:
            target = Path(tmp) / "rus.traineddata"
            payload = b"tesseract-model-bytes-v1"
            target.write_bytes(payload)
            digest = hashlib.sha256(payload).hexdigest()

            tess_profile._VERIFIED_SHA_BY_STAT.clear()
            with patch.object(hashlib, "file_digest", wraps=hashlib.file_digest) as spy_hash:
                tess_profile.verify(target, digest)
                tess_profile.verify(target, digest)
                self.assertEqual(spy_hash.call_count, 1)

            # Mutating file content changes size/mtime -> cache miss -> fail closed on mismatch.
            target.write_bytes(b"tampered-bytes-different-length")
            with self.assertRaisesRegex(ValueError, "Tesseract SHA mismatch"):
                tess_profile.verify(target, digest)

            # Replacing with symlink fails closed immediately.
            link_path = Path(tmp) / "link.traineddata"
            os.symlink(target, link_path)
            with self.assertRaisesRegex(ValueError, "missing or unsafe"):
                tess_profile.verify(link_path, digest)

    def test_control_lock_sha_is_cached_by_stat(self) -> None:
        affine._CONTROL_LOCK_SHA_CACHE.clear()
        with patch.object(affine, "sha", wraps=affine.sha) as spy_sha:
            d1 = affine._cached_control_lock_sha()
            d2 = affine._cached_control_lock_sha()
            self.assertEqual(d1, d2)
            self.assertEqual(spy_sha.call_count, 1)

    def test_observe_page_runs_branch_a_once_across_prepared_and_ocr(self) -> None:
        im = Image.new("RGB", (180, 120), "white")
        draw = ImageDraw.Draw(im)
        draw.rectangle((10, 10, 160, 90), outline="black", width=2)
        meta = {
            "page": 1,
            "geometry": {"object": [1, 0], "rotate": 0, "media": [0, 0, 180, 120], "crop": [0, 0, 180, 120], "unit": 1},
            "native": {"visible": "", "hidden": "", "glyphs": []},
            "raster": [],
            "operators": {},
        }
        fake_words = [
            {
                "text": "100,00",
                "confidence": 92.0,
                "block": 1,
                "paragraph": 1,
                "line": 1,
                "quad": [[20, 20], [80, 20], [80, 40], [20, 40]],
            }
        ]
        branch_calls = {"n": 0}
        orig_branch_a = page_prep.run_branch_a

        def _counting_branch_a(img, **kwargs):
            branch_calls["n"] += 1
            return orig_branch_a(img, **kwargs)

        with (
            patch.object(page_pipeline.worker, "inventory", return_value={"pages": 1, "renderer": 1, "gaps": []}),
            patch.object(page_pipeline.worker, "render", return_value=(meta, im)),
            patch.object(page_prep.worker, "rasterize", return_value=im),
            patch.object(page_prep.worker, "tesseract", return_value=fake_words),
            patch.object(page_prep, "run_branch_a", side_effect=_counting_branch_a),
            patch("adapters.ocr.geometry.page_orient.run_branch_a", side_effect=_counting_branch_a),
            patch.object(page_pipeline, "table", return_value=[]),
        ):
            res = page_pipeline.observe_page(
                Path("dummy.pdf"), {"page": 1, "object": [1, 0], "rotate": 0, "images": []}
            )
        self.assertEqual(res.status, "OK")
        self.assertEqual(branch_calls["n"], 1)
        self.assertIn("prepared", res.records[0]["profiles"])
        self.assertIn("ocr", res.records[0]["profiles"])


class PluginRegistryAndSpatialDedupTests(unittest.TestCase):
    def test_table_detection_orchestrator_uses_registered_channel_plugins(self) -> None:
        called: list[str] = []
        reg = default_channel_registry()

        from adapters.ocr.contracts.grid import Segment

        class _SpyVectorChannel:
            name = "vector"

            def detect(self, inp: ChannelDetectionInput) -> ChannelEvidence:
                called.append("vector")
                segs = (
                    Segment("H", 10.0, 10.0, 210.0, 10.0),
                    Segment("H", 10.0, 50.0, 210.0, 50.0),
                    Segment("H", 10.0, 90.0, 210.0, 90.0),
                    Segment("V", 10.0, 10.0, 10.0, 90.0),
                    Segment("V", 110.0, 10.0, 110.0, 90.0),
                    Segment("V", 210.0, 10.0, 210.0, 90.0),
                )
                return ChannelEvidence(
                    channel="vector",
                    status="ok",
                    x_axes=(10.0, 110.0, 210.0),
                    y_axes=(10.0, 50.0, 90.0),
                    segments=segs,
                    meta={"segments_used": len(segs)},
                )

        reg.register(_SpyVectorChannel())
        orch = TableDetectionOrchestrator(channel_registry=reg)
        toks = [
            Token("t1", (20.0, 18.0, 60.0, 38.0), "A"),
            Token("t2", (120.0, 18.0, 170.0, 38.0), "10"),
            Token("t3", (20.0, 58.0, 60.0, 78.0), "B"),
            Token("t4", (120.0, 58.0, 170.0, 78.0), "20"),
        ]
        doc, _bundles = orch.recognize(
            page=1,
            table_id="plug0",
            tokens=toks,
            page_size_px=(240.0, 120.0),
            dpi=300,
        )
        self.assertEqual(called, ["vector"])
        self.assertTrue(doc["invariants"]["passed"])
        self.assertEqual(len(doc["cells"]), 4)

    def test_deduplicate_tile_words_spatial_hash_scales_and_dedups(self) -> None:
        words = []
        for row in range(60):
            for col in range(20):
                x0 = col * 90.0
                y0 = row * 35.0
                words.append(
                    {
                        "block": row,
                        "paragraph": 0,
                        "line": 0,
                        "text": f"w{row}_{col}",
                        "confidence": 92.0,
                        "quad": [[x0, y0], [x0 + 60.0, y0], [x0 + 60.0, y0 + 20.0], [x0, y0 + 20.0]],
                    }
                )
        # Add 100 exact/near duplicates along tile seams.
        for i in range(100):
            dup = dict(words[i])
            dup["confidence"] = 80.0
            words.append(dup)
        t0 = time.monotonic()
        kept = deduplicate_tile_words(words)
        elapsed = time.monotonic() - t0
        self.assertEqual(len(kept), 1200)
        self.assertLess(elapsed, 0.5)


if __name__ == "__main__":
    unittest.main()
