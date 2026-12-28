"""Unit tests for domain-neutral tools/chaos_gen (12 axes, warp, PDF/Office emitters)."""

from __future__ import annotations

import hashlib
import io
import unittest
import zipfile
from pathlib import Path

from ops.scratch import Scratch
from tools.chaos_gen import (
    AXIS_NAMES,
    MAX_INVERSE_WARP_ERROR_PT,
    AxisVector,
    ContentProfile,
    SingleSourceChaosGenerator,
    WarpParams,
    derive_doc_key,
    latin_hypercube_sample,
    summarize_pdf_structure,
    verify_inverse_warp_error,
    warp_params_for_severity,
    warp_rect_to_polygon_mpt,
)
from tools.eval.snapshots import validate_snapshot


class ChaosGenTests(unittest.TestCase):
    def test_deterministic_doc_key_sha256(self) -> None:
        k1 = derive_doc_key(20261224, 3, 1)
        k2 = derive_doc_key(20261224, 3, 1)
        expected = hashlib.sha256(b"20261224||3||1").hexdigest()
        self.assertEqual(k1, k2)
        self.assertEqual(k1, expected)
        self.assertNotEqual(k1, derive_doc_key(20261224, 3, 2))
        with self.assertRaises(ValueError):
            derive_doc_key(1, -1, 0)

    def test_12_axes_lhs_and_batch_generation(self) -> None:
        self.assertEqual(len(AXIS_NAMES), 12)
        vecs = latin_hypercube_sample(200, seed=42, profile="ci_daily")
        self.assertEqual(len(vecs), 200)
        self.assertEqual(len({v.format_family for v in vecs}), 8)

        gen = SingleSourceChaosGenerator(master_seed=42)
        with Scratch() as tmp:
            out_dir = Path(tmp) / "chaos"
            rep = gen.generate_batch(count=200, profile="ci_daily", out_dir=out_dir, render_artifacts_limit=12)
            self.assertTrue(rep["ok"], rep)
            self.assertEqual(rep["families"], 200)
            self.assertEqual(len(rep["formats_covered"]), 8)
            self.assertLess(rep["max_inverse_warp_error_pt"], MAX_INVERSE_WARP_ERROR_PT)
            self.assertTrue(any(out_dir.glob("*.pdf")))
            self.assertTrue(any(out_dir.glob("*.xlsx")))
            self.assertTrue(any(out_dir.glob("*.ods")))
            self.assertTrue(any(out_dir.glob("*.docx")))
            self.assertTrue(any(out_dir.glob("*.xml")))
            self.assertTrue(any(out_dir.glob("*.zip")))

    def test_analytical_warp_accuracy_and_16_vertex_polygon(self) -> None:
        for severity in ("none", "mild", "moderate", "severe"):
            params = warp_params_for_severity(severity, seed=1337)
            chk = verify_inverse_warp_error(params)
            self.assertTrue(chk["ok"])
            self.assertLess(chk["max_error_pt"], 0.00051)
            tight, poly = warp_rect_to_polygon_mpt((40000, 50000, 300000, 200000), params)
            self.assertEqual(len(poly), 16)
            self.assertEqual(len(tight), 4)
            self.assertLess(tight[0], tight[2])
            self.assertLess(tight[1], tight[3])

        # Singular matrix must fail closed.
        with self.assertRaises(ValueError):
            verify_inverse_warp_error(WarpParams(cyl_radius_pt=50.0))

    def test_adversarial_pdf_500p_and_office_traps(self) -> None:
        profile = ContentProfile(doc_title="Synthetic Ledger", item_prefix="OBJ")
        gen = SingleSourceChaosGenerator(master_seed=99, profile=profile)

        # PDF with all 5 adversarial traps + scan image
        vec_pdf = AxisVector(
            format_family="pdf_mixed",
            page_count_tier=2,
            layout_topology="sidebar_stamp",
            table_span_complexity=1,
            numeric_scale_precision="scale_k1000",
            tetrad_density="dense_all_four",
            author_error_rate="single_product_error",
            pdf_adversarial_traps="all_traps",
            geometric_warp_severity="severe",
            scan_degradation="speckle_jpeg",
            office_traps="none",
            container_encoding="plain_utf8",
        )
        art_pdf = gen.emit_dual(1, 0, vec_pdf, render_artifact=True)
        self.assertIsNotNone(art_pdf.artifact_bytes)
        pdf_sum = summarize_pdf_structure(art_pdf.artifact_bytes or b"")
        self.assertTrue(pdf_sum["is_pdf17"])
        self.assertTrue(pdf_sum["has_eof"])
        self.assertTrue(pdf_sum["has_tounicode"])
        self.assertTrue(pdf_sum["has_tr3"])
        self.assertTrue(pdf_sum["has_ocg"])
        self.assertTrue(pdf_sum["has_ocmd"])
        self.assertTrue(pdf_sum["has_white_overlay"])
        self.assertTrue(pdf_sum["has_form_xobject"])
        self.assertTrue(pdf_sum["has_image_xobject"])
        validate_snapshot(art_pdf.reference_snapshot)
        # Verify global scale modifier and 4-state tetrad were emitted into DocIR snapshot.
        self.assertEqual(len(art_pdf.reference_snapshot["global_modifiers"]), 1)
        states = {
            c.get("value_state")
            for c in art_pdf.reference_snapshot["pages"][0]["blocks"][1]["table"]["cells"]
            if c.get("col") == 4 and c.get("row", 0) > 0
        }
        self.assertEqual(states, {"zero", "empty", "absent", "gap"})

        # Nightly 500-page PDF
        vec_500 = AxisVector(
            **{
                **vec_pdf.to_dict(),
                "format_family": "pdf_vector",
                "page_count_tier": 500,
                "pdf_adversarial_traps": "none",
            }
        )
        art_500 = gen.emit_dual(2, 0, vec_500, render_artifact=True)
        self.assertEqual(len(art_500.reference_snapshot["pages"]), 500)
        self.assertTrue((art_500.artifact_bytes or b"").startswith(b"%PDF-1.7"))

        # XLSX broken formula cache
        vec_xlsx = AxisVector(
            **{
                **vec_pdf.to_dict(),
                "format_family": "xlsx",
                "office_traps": "stale_formula_cache",
                "tetrad_density": "none",
            }
        )
        art_xlsx = gen.emit_dual(3, 0, vec_xlsx, render_artifact=True)
        with zipfile.ZipFile(io.BytesIO(art_xlsx.artifact_bytes or b"")) as zf:
            sheet1 = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
            wb = zf.read("xl/workbook.xml").decode("utf-8")
            self.assertIn("999999.99", sheet1)
            self.assertIn("<f>", sheet1)
            self.assertIn('state="hidden"', wb)

        # ODS repeated=1024
        vec_ods = AxisVector(**{**vec_pdf.to_dict(), "format_family": "ods", "office_traps": "ods_repeated_1024"})
        art_ods = gen.emit_dual(4, 0, vec_ods, render_artifact=True)
        with zipfile.ZipFile(io.BytesIO(art_ods.artifact_bytes or b"")) as zf:
            content = zf.read("content.xml").decode("utf-8")
            self.assertIn('table:number-columns-repeated="1024"', content)

        # DOCX track changes + vanish + mc:AlternateContent
        vec_docx = AxisVector(**{**vec_pdf.to_dict(), "format_family": "docx", "office_traps": "docx_track_changes"})
        art_docx = gen.emit_dual(5, 0, vec_docx, render_artifact=True)
        with zipfile.ZipFile(io.BytesIO(art_docx.artifact_bytes or b"")) as zf:
            dxml = zf.read("word/document.xml").decode("utf-8")
            self.assertIn("<w:ins", dxml)
            self.assertIn("<w:del", dxml)
            self.assertIn("<w:vanish/>", dxml)
            self.assertIn("<mc:AlternateContent>", dxml)

        # Nested ZIP container with inaccessible branch
        vec_zip = AxisVector(
            **{**vec_pdf.to_dict(), "format_family": "container_zip", "container_encoding": "inaccessible_branch"}
        )
        art_zip = gen.emit_dual(6, 0, vec_zip, render_artifact=True)
        with zipfile.ZipFile(io.BytesIO(art_zip.artifact_bytes or b"")) as zf:
            names = set(zf.namelist())
            self.assertIn("a/nested.zip", names)
            self.assertIn("b/payload.xml", names)
            self.assertIn("restricted/UNAVAILABLE.marker", names)


if __name__ == "__main__":
    unittest.main()
