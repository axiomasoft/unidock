"""Tests for 10 synthetic PDF traps, G0-G11 trust gates, Smart DPI/tiling, schema v2, and render worker."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from jsonschema import Draft202012Validator
from PIL import Image

from adapters.ocr.engines import worker
from adapters.ocr.geometry.tiling import (
    compute_smart_dpi,
    deduplicate_tile_words,
    obb_unrotate_crop,
    plan_smart_dpi_and_tiling,
    to_pdf_mpt,
)
from adapters.ocr.verification.text_trust import text_layer_trustworthy
from tools.security.audit import run_audit

ROOT = Path(__file__).resolve().parents[2]
TRAPS_DIR = ROOT / "tests/fixtures/pdf_traps"


class PdfGatekeeperAndTrapsTests(unittest.TestCase):
    def test_trap_manifest_synthetic_isolation_and_files(self) -> None:
        manifest = json.loads((TRAPS_DIR / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["cohort"], "synthetic")
        self.assertTrue(manifest["excluded_from_evaluation"])
        self.assertEqual(manifest["count"], 10)
        for entry in manifest["traps"]:
            path = TRAPS_DIR / entry["file"]
            self.assertTrue(path.is_file(), f"missing trap {entry['file']}")
            self.assertEqual(path.stat().st_size, entry["bytes"])

    def test_trust_gates_zero_fn_and_technical_code_fp_protection(self) -> None:
        # Clean Russian + technical designations must pass.
        clean_meta = {
            "native": {
                "visible": (
                    "Кабель силовой КВВГнг-FRLS 4х1,5 для монтажа в трубе DN100 PN16. "
                    "Документ содержит полное описание конструкции и основных параметров изделия."
                )
            }
        }
        clean = text_layer_trustworthy(clean_meta)
        self.assertTrue(clean.trustworthy, clean.to_dict())
        self.assertFalse(clean.suspicious_text_layer)
        self.assertGreaterEqual(clean.score, 0.88)

        # G0: unmapped numeric token
        g0 = text_layer_trustworthy({"native": {"visible": "Сумма 12345", "r_unmap": 0.0, "numeric_unmap": 1}})
        self.assertFalse(g0.trustworthy)
        self.assertIn("G0", g0.failed_gates)

        # G1: replacement / PUA chars
        g1 = text_layer_trustworthy({"native": {"visible": "Ошибка \ufffd\ue001\ufffd текста"}})
        self.assertFalse(g1.trustworthy)
        self.assertIn("G1", g1.failed_gates)

        # G2: Type3 ratio
        g2 = text_layer_trustworthy({"native": {"visible": "Обычный текст", "r_type3": 0.05}})
        self.assertFalse(g2.trustworthy)
        self.assertIn("G2", g2.failed_gates)

        # G3: occluded / ghost / ActualText
        g3 = text_layer_trustworthy({"native": {"visible": "Обычный текст", "r_occ": 0.01}})
        self.assertFalse(g3.trustworthy)
        self.assertIn("G3", g3.failed_gates)

        # G4: ink check mismatch
        g4 = text_layer_trustworthy({"native": {"visible": "Обычный текст", "r_ink": 0.25}})
        self.assertFalse(g4.trustworthy)
        self.assertIn("G4", g4.failed_gates)

        # G5: intra-word Cyrillic+Latin mixing
        g5 = text_layer_trustworthy({"native": {"visible": "Кaбель рaбота тeст нoмер"}})
        self.assertFalse(g5.trustworthy)
        self.assertIn("G5", g5.failed_gates)

        # G6: Latin-1 mojibake
        g6 = text_layer_trustworthy({"native": {"visible": "ÀÁÂÃÄÅÆÇ ÈÉÊËÌÍÎÏ"}})
        self.assertFalse(g6.trustworthy)
        self.assertIn("G6", g6.failed_gates)

        # G7: Caesar shift
        g7 = text_layer_trustworthy({"native": {"visible": "!@#$% ^&*() !@#$% ^&*() !@#$%"}})
        self.assertFalse(g7.trustworthy)
        self.assertIn("G7", g7.failed_gates)

        # G8: vowel ratio extreme
        g8 = text_layer_trustworthy({"native": {"visible": "бвгджзклмнпрстфхцчшщбвгджзклмнпрст"}})
        self.assertFalse(g8.trustworthy)
        self.assertIn("G8", g8.failed_gates)

        # G9: Russian bigram anomaly
        g9 = text_layer_trustworthy({"native": {"visible": "жъшщфцчъжшщфцчъжшщфцчъжшщфцчъжшщфцчъ"}})
        self.assertFalse(g9.trustworthy)
        self.assertIn("G9", g9.failed_gates)

        # G10 & G11: width ratio and glued tokens
        g10 = text_layer_trustworthy({"native": {"visible": "Обычный текст", "r_width": 0.2}})
        self.assertIn("G10", g10.failed_gates)
        g11 = text_layer_trustworthy({"native": {"visible": "а" * 40}})
        self.assertIn("G11", g11.failed_gates)

        # JBIG2 lossy substitution risk blocks native trust
        jb2 = text_layer_trustworthy(
            {
                "native": {"visible": "Обычный чистый текст документа"},
                "jbig2_lossy_substitution_risk": True,
            }
        )
        self.assertFalse(jb2.trustworthy)

    def test_smart_dpi_tiling_iou_mpt_and_obb(self) -> None:
        self.assertEqual(compute_smart_dpi(cap_height_mm=2.5), 330)
        self.assertEqual(compute_smart_dpi(cap_height_mm=1.8), 460)
        self.assertEqual(compute_smart_dpi(cap_height_mm=10.0), 150)
        self.assertEqual(compute_smart_dpi(cap_height_mm=0.5), 600)

        a1_plan = plan_smart_dpi_and_tiling(1684.0, 2384.0, cap_height_mm=2.5)
        self.assertEqual(a1_plan.mode, "tiled")
        self.assertEqual(a1_plan.overlap_px, 256)
        self.assertLessEqual(len(a1_plan.tiles), 64)

        words = [
            {"text": "100", "confidence": 95.0, "quad": [[10, 10], [50, 10], [50, 30], [10, 30]]},
            {"text": "100", "confidence": 80.0, "quad": [[12, 11], [51, 11], [51, 31], [12, 31]]},
            {"text": "200", "confidence": 90.0, "quad": [[100, 10], [140, 10], [140, 30], [100, 30]]},
        ]
        deduped = deduplicate_tile_words(words, iou_threshold=0.45)
        self.assertEqual([w["text"] for w in deduped], ["100", "200"])

        self.assertEqual(to_pdf_mpt(123.4564), 123456)
        self.assertLess(abs(to_pdf_mpt(123.45649) / 1000.0 - 123.45649), 0.00051)
        with self.assertRaises(ValueError):
            to_pdf_mpt(1e12)

        img = Image.new("L", (200, 200), 255)
        cropped, coeffs = obb_unrotate_crop(img, [(20, 40), (120, 60), (116, 80), (16, 60)])
        self.assertGreater(cropped.width, 90)
        self.assertEqual(len(coeffs), 6)

    def test_render_worker_live_on_synthetic_traps(self) -> None:
        try:
            worker.find_render_worker()
        except RuntimeError as exc:
            if str(exc) == "pdf_render_worker_not_found":
                self.skipTest("pdf-render-worker binary not built in Python-only environment")
            raise
        p6 = TRAPS_DIR / "06_vector_table_grid.pdf"
        inv = worker.inventory(p6)
        self.assertEqual(inv["pages"], 1)
        self.assertIn("hayro", inv["backend"])

        meta, im = worker.render(p6, 1, 150)
        self.assertEqual(im.mode, "RGBA")
        self.assertGreater(meta["ink_check"]["dark_pixels"], 0)

        p10 = TRAPS_DIR / "10_oversized_a1_and_tr3_injection.pdf"
        tile_meta, tile_im = worker.render(p10, 1, 72, tile=(0, 0, 512, 512), strip_annotations=True)
        self.assertEqual(tile_im.size, (512, 512))
        self.assertEqual(tile_meta["stripped_sig_annots"], 1)

    def test_observation_v2_schema_and_poppler_free_audit(self) -> None:
        schema = json.loads((ROOT / "schemas/ocr/v2/observation.json").read_text(encoding="utf-8"))
        validator = Draft202012Validator(schema)
        sample = {
            "v": 2,
            "page": 1,
            "row": 1,
            "cells": {},
            "strings": {},
            "source_sha": "a" * 64,
            "method": "b" * 64,
            "observation": {
                "kind": "region",
                "status": "NATIVE_ONLY",
                "object": [3, 0],
                "rotate": 0,
                "crop": ["0", "0", "595", "842"],
                "unit": "1",
                "profiles": {},
                "gaps": [],
                "engine": "c" * 64,
                "weights": "d" * 64,
                "trust_gates": {
                    "trustworthy": True,
                    "suspicious_text_layer": False,
                    "score": 0.96,
                    "failed_gates": [],
                },
                "suspicious_text_layer": False,
                "smart_dpi": 330,
                "render_backend": "hayro-0.7.1-zero-fs",
            },
        }
        validator.validate(sample)

        audit = run_audit(None, require_advisory_db=False, require_active_graph=False)
        self.assertTrue(audit["poppler_gpl_free"], audit["poppler_violations"])
        self.assertEqual(audit["poppler_violations"], [])


if __name__ == "__main__":
    unittest.main()
