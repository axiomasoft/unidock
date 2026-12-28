"""Unit and GT-01..GT-07 regression tests for the two-branch RGB geometry pipeline."""

from __future__ import annotations

import hashlib
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from jsonschema import Draft202012Validator
from PIL import Image, ImageDraw

from adapters.ocr.detection import grid as layout_grid
from adapters.ocr.geometry import (
    DETERMINISTIC_ORT_CONFIG,
    GAP_ORIENTATION_AMBIGUOUS,
    GAP_TRANSFORM_INVALID,
    ROUNDTRIP_THRESHOLD_PT,
    Affine2D,
    GeometryOnnxRuntime,
    GridMesh,
    TransformDag,
    TransformNode,
    arbitrate_quadrant,
    classify_header_axis_cw,
    estimate_skew,
    fit_normalized_dlt,
    is_trapezoid_significant,
    mitchell_netravali_weight,
    needs_vector_rerender,
    nick_binarize_lines_only,
    run_branch_a,
    run_branch_b,
    upscale_crop_if_small,
    validate_transform_dag,
    verify_geometry_manifests,
)
from adapters.ocr.geometry import affine as layout_geom
from adapters.ocr.geometry.onnx_runtime import (
    build_deterministic_session_options,
    deterministic_provider_options,
)
from adapters.ocr.service import page_prep as layout_page

ROOT = Path(__file__).resolve().parents[2]


class _FakeSessionOpts:
    def __init__(self) -> None:
        self.intra_op_num_threads = 0
        self.inter_op_num_threads = 0
        self.execution_mode = None
        self.graph_optimization_level = None
        self.use_deterministic_compute = False
        self.entries: dict[str, str] = {}

    def add_session_config_entry(self, key: str, value: str) -> None:
        self.entries[key] = value


class _FakeOrt:
    SessionOptions = _FakeSessionOpts
    ExecutionMode = SimpleNamespace(ORT_SEQUENTIAL="SEQ")
    GraphOptimizationLevel = SimpleNamespace(ORT_ENABLE_EXTENDED="EXT")

    def __init__(self) -> None:
        self.calls: list[tuple[str, _FakeSessionOpts, list]] = []

    def InferenceSession(self, path: str, *, sess_options: _FakeSessionOpts, providers: list):
        self.calls.append((path, sess_options, providers))
        return {"loaded": path}


class ScanGeometryPipelineTests(unittest.TestCase):
    def test_geometry_manifests_and_sha256sums(self) -> None:
        verified = verify_geometry_manifests()
        self.assertEqual(len(verified), 7)
        rt = GeometryOnnxRuntime(ort_module=None)
        self.assertEqual(
            set(rt.list_models()),
            {
                "pp_lcnet_x1_0_doc_ori",
                "pp_lcnet_x1_0_textline_ori",
                "pp_doclayout_m",
                "pp_doclayout_l",
                "uvdoc",
                "pp_ocrv4_mobile_seal_det",
            },
        )
        # Missing onnxruntime fails closed with ORT_UNAVAILABLE.
        with patch.dict("sys.modules", {"onnxruntime": None}):
            res = rt.create_session("uvdoc")
        self.assertEqual(res.status, "ORT_UNAVAILABLE")

        # Deterministic ORT session config verified via fake runtime.
        fake_ort = _FakeOrt()
        opts = build_deterministic_session_options(fake_ort)
        self.assertEqual(opts.intra_op_num_threads, 1)
        self.assertEqual(opts.inter_op_num_threads, 1)
        self.assertEqual(opts.execution_mode, "SEQ")
        self.assertTrue(opts.use_deterministic_compute)
        self.assertEqual(opts.entries["session.disable_tf32"], "1")
        gpu_providers = deterministic_provider_options(use_gpu=True)
        self.assertEqual(gpu_providers[0][1]["use_tf32"], 0)
        self.assertEqual(DETERMINISTIC_ORT_CONFIG["max_retries"], 0)

    def test_uvdoc_flat_skip_and_folded_rollback(self) -> None:
        rt = GeometryOnnxRuntime(ort_module=_FakeOrt())
        flat = GridMesh.flat(45, 31, 595.0, 842.0)
        self.assertEqual(rt.evaluate_uvdoc_mesh(flat, straightness_ratio=0.5).status, "SKIPPED_FLAT")

        import math

        pts = []
        for r in range(31):
            v = r / 30.0
            for c in range(45):
                u = c / 44.0
                pts.append((u * 595.0, v * 842.0 + 18.0 * math.sin(math.pi * u)))
        curved = GridMesh(45, 31, pts)
        ok = rt.evaluate_uvdoc_mesh(curved, straightness_ratio=0.60)
        self.assertEqual(ok.status, "OK")
        self.assertFalse(ok.rolled_back)

        bad_pts = list(pts)
        idx = 10 * 45 + 10
        bad_pts[idx] = (bad_pts[idx][0] + 60.0, bad_pts[idx][1] + 60.0)
        rb = rt.evaluate_uvdoc_mesh(GridMesh(45, 31, bad_pts), straightness_ratio=0.60)
        self.assertEqual(rb.status, "ROLLED_BACK")
        self.assertTrue(rb.rolled_back)
        self.assertEqual(rb.gap, "dewarp_rolled_back")

    def test_polygon_accepts_8_points_and_rejects_self_intersection(self) -> None:
        oct_pts = [
            (10, 10),
            (50, 8),
            (90, 10),
            (92, 30),
            (90, 50),
            (50, 52),
            (10, 50),
            (8, 30),
        ]
        poly = layout_geom.polygon(oct_pts, (200, 200))
        self.assertEqual(len(poly), 8)
        with self.assertRaises(ValueError):
            layout_geom.polygon([(10, 10), (90, 50), (90, 10), (10, 50)], (200, 200))
        with self.assertRaises(ValueError):
            layout_geom.polygon([(10, 10), (20, 10)], (200, 200))

    def test_ocr_v2_schema_accepts_8pt_polygon_and_seal(self) -> None:
        schema = json.loads((ROOT / "schemas/ocr/v2/observation.json").read_text(encoding="utf-8"))
        val = Draft202012Validator(schema)
        base = {
            "v": 2,
            "page": 1,
            "row": 2,
            "cells": {},
            "strings": {},
            "source_sha": "a" * 64,
            "method": "b" * 64,
        }
        val.validate(
            {
                **base,
                "observation": {
                    "kind": "word",
                    "profile": "prepared",
                    "text": "12,34",
                    "confidence": 0.95,
                    "px": [[0, 0], [10, 0], [10, 10], [0, 10]],
                    "pdf_mpt": [[i * 1000, (i % 2) * 5000] for i in range(8)],
                },
            }
        )
        val.validate(
            {
                **base,
                "observation": {
                    "kind": "seal",
                    "pdf_mpt": [[0, 0], [40000, 0], [40000, 40000], [0, 40000]],
                    "chromatic_ratio": 0.42,
                    "confidence": 0.91,
                },
            }
        )

    def test_branch_a_b_stamp_suppression_preserves_comma_and_minus(self) -> None:
        im = Image.new("RGB", (200, 100), (252, 252, 252))
        draw = ImageDraw.Draw(im)
        draw.ellipse((55, 10, 145, 90), fill=(70, 110, 225))
        # Black digit, minus (6x2), comma (2x3).
        draw.rectangle((80, 35, 86, 65), fill=(15, 15, 20))
        draw.rectangle((92, 49, 98, 51), fill=(15, 15, 20))
        draw.rectangle((106, 62, 108, 65), fill=(15, 15, 20))
        branch_a = run_branch_a(im)
        self.assertTrue(branch_a.seal_detector_triggered)
        self.assertEqual(branch_a.evidence_rgb_sha256, hashlib.sha256(im.tobytes()).hexdigest())
        branch_b = run_branch_b(im, branch_a)
        self.assertTrue(branch_b.stamp_suppressed)
        self.assertTrue(branch_b.bg_normalized)
        # Comma & minus stay dark; stamp background clears near white.
        self.assertLess(branch_b.ocr_gray.getpixel((95, 50)), 140)
        self.assertLess(branch_b.ocr_gray.getpixel((107, 63)), 140)
        self.assertGreater(branch_b.ocr_gray.getpixel((70, 50)), 210)
        nick = nick_binarize_lines_only(branch_b.ocr_gray)
        self.assertEqual(nick.size, im.size)

    def test_region_view_dag_and_roundtrip_under_0_00051pt(self) -> None:
        im = Image.new("RGB", (200, 200), (255, 255, 255))
        meta = {
            "page": 1,
            "size": [200, 200],
            "geometry": {
                "object": [1, 0],
                "rotate": 0,
                "media": [0, 0, 200, 200],
                "crop": [0, 0, 200, 200],
                "unit": 1,
            },
            "operators": [],
            "device": (1, 0, 0, 1, 0, 0),
        }
        tr = layout_geom.transform(meta, 72, None)
        view, dag = layout_geom.region_view_dag(im, tr, (20, 20, 140, 80), 0, skew=3.0, ratio=1.5, pad=(12, 12, 12, 12))
        validate_transform_dag(dag)
        self.assertTrue(dag["roundtrip"]["valid"])
        self.assertLess(dag["roundtrip"]["max_error_pt"], ROUNDTRIP_THRESHOLD_PT)
        self.assertGreater(view.width, 120)

        # Normalized DLT & trapezoid gate.
        src = [(0.0, 0.0), (500.0, 0.0), (500.0, 700.0), (0.0, 700.0)]
        dst = [(12.0, 8.0), (492.0, 18.0), (502.0, 696.0), (4.0, 688.0)]
        self.assertTrue(is_trapezoid_significant(dst))
        h, cond2, min_w = fit_normalized_dlt(src, dst, 500.0, 700.0)
        self.assertLessEqual(cond2, 50.0)
        self.assertGreaterEqual(min_w, 0.1)
        self.assertIsNotNone(h.inverse())

        # Corrupted DAG fails closed with geom_transform_invalid.
        bad_dag = TransformDag(
            page=1,
            region="p",
            renderer="a" * 64,
            raw_crop=[0, 0, 100, 100],
            crop=[0, 0, 100, 100],
            user_unit=1_000_000,
            rotate=0,
            dpi=72,
            buffer_px=[100, 100],
        )
        bad_dag.add_node(
            TransformNode(
                id="bad",
                parent=None,
                depth=0,
                source="a",
                target="b",
                level="page_root",
                kind="affine",
                op="singular",
                provenance="test",
                affine_fwd=Affine2D((0.0, 0.0, 0.0, 0.0, 0.0, 0.0)),
            )
        )
        rt = bad_dag.verify_roundtrip(100.0, 100.0)
        self.assertFalse(rt["valid"])
        self.assertEqual(rt["gap"], GAP_TRANSFORM_INVALID)

    def test_full_range_deskew_and_single_pass_page_read(self) -> None:
        im = Image.new("RGB", (400, 400), (255, 255, 255))
        draw = ImageDraw.Draw(im)
        for y in range(60, 340, 28):
            draw.line((40, y, 360, y), fill=(20, 20, 20), width=3)
        for x in range(60, 340, 45):
            draw.line((x, 40, x, 360), fill=(20, 20, 20), width=3)
        skewed = im.rotate(-10.0, resample=Image.Resampling.BILINEAR, fillcolor=(255, 255, 255))
        est = estimate_skew(skewed)
        self.assertGreater(abs(est.angle_deg), 5.0)
        self.assertAlmostEqual(layout_grid.skew(skewed), est.angle_deg, places=3)

        meta = {
            "page": 1,
            "geometry": {
                "object": [1, 0],
                "rotate": 0,
                "media": [0, 0, 400, 400],
                "crop": [0, 0, 400, 400],
                "unit": 1,
            },
            "native": {"visible": "", "hidden": "", "glyphs": []},
            "raster": [],
            "operators": {},
        }
        with patch.object(
            layout_page.worker,
            "tesseract",
            return_value=[{"text": "100,50", "confidence": 96.0, "quad": [[10, 10], [50, 10], [50, 30], [10, 30]]}],
        ) as mock_tess:
            res = layout_page.read("dummy.pdf", 1, "ocr", preview=(meta, skewed))
        # Must call Tesseract EXACTLY ONCE (no 4-pass orientation loop).
        self.assertEqual(mock_tess.call_count, 1)
        self.assertEqual(res["status"], layout_page.STATUS_OK)
        validate_transform_dag(res["transform_dag"])

    def test_orientation_arbitration_and_legacy_bans_removed(self) -> None:
        amb = arbitrate_quadrant((0.36, 0.30, 0.20, 0.14), (0.25, 0.25, 0.25, 0.25))
        self.assertTrue(amb.ambiguous)
        self.assertEqual(amb.gap, GAP_ORIENTATION_AMBIGUOUS)

        strong = arbitrate_quadrant((0.05, 0.85, 0.05, 0.05), (0.25, 0.25, 0.25, 0.25), volume_consensus_cw=0)
        self.assertEqual(strong.quadrant_cw, 90)
        self.assertFalse(strong.volume_consensus_applied)

        vert = Image.new("L", (40, 160), 255)
        draw = ImageDraw.Draw(vert)
        for x in (10, 20, 30):
            draw.line((x, 15, x, 145), fill=15, width=2)
        self.assertEqual(classify_header_axis_cw(vert, vertical_prior_cw=270), 270)
        self.assertEqual(classify_header_axis_cw(vert, vertical_prior_cw=270, textline_flip_180=True), 90)

        self.assertAlmostEqual(mitchell_netravali_weight(0.0), 8.0 / 9.0, places=12)
        self.assertTrue(needs_vector_rerender(6.5))
        up, _ = upscale_crop_if_small(Image.new("L", (40, 20), 255), median_cap_px=15.0)
        self.assertEqual(up.getpixel((0, 0)), 255)

        # Ensure forbidden legacy operations are gone from refactored modules.
        local_src = (ROOT / "adapters/ocr/service/local.py").read_text(encoding="utf-8") + (
            ROOT / "adapters/ocr/service/page_pipeline.py"
        ).read_text(encoding="utf-8")
        self.assertNotIn("MedianFilter", local_src)
        self.assertNotIn("autocontrast", local_src)
        geom_src = (ROOT / "adapters/ocr/geometry/affine.py").read_text(encoding="utf-8")
        self.assertNotIn("LANCZOS", geom_src)
        retry_src = (ROOT / "adapters/ocr/cascade/retry.py").read_text(encoding="utf-8") + (
            ROOT / "adapters/ocr/arbitration/cell_retry.py"
        ).read_text(encoding="utf-8")
        self.assertNotIn("LANCZOS", retry_src)
        self.assertNotIn("autocontrast", retry_src)
        grid_src = (ROOT / "adapters/ocr/detection/grid.py").read_text(encoding="utf-8")
        self.assertNotIn("range(-25, 26)", grid_src)
        page_src = (ROOT / "adapters/ocr/service/page_prep.py").read_text(encoding="utf-8")
        self.assertNotIn("autocontrast", page_src)


if __name__ == "__main__":
    unittest.main()
