"""A renderer label cannot overrule the page's PDF operator scan."""

from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from PIL import Image

from adapters.ocr.service import page_pipeline
from adapters.ocr.service.page_pipeline import _append_primary_metadata


class NativeVisibility(TestCase):
    def setUp(self):
        self.ops = dict(
            text_ops=1,
            hidden_oc_text_ops=0,
            invisible_text_ops=0,
            clip_text_ops=0,
            clipped_text_ops=0,
            low_contrast_text_ops=0,
        )

    def records(self, **source):
        primary = dict(
            geometry=dict(object=[1, 0], unit=1, rotate=0, crop=[0, 0, 100, 100]),
            native=dict(visible="public", hidden="prior", glyphs=[]),
            images=[],
        )
        gaps, rows = [], []
        _append_primary_metadata(primary, ({}, None), dict(images=[], **source), {}, rows, gaps)
        return rows, gaps

    def test_operator_warnings_hide_native_even_without_images(self):
        sources = [
            dict(method="transport"),
            dict(operators={}),
            dict(operators=self.ops, page_metadata_incomplete=True),
            dict(operators=self.ops, page_metadata_incomplete=None),
            dict(operators=self.ops, page_metadata_incomplete=0),
            dict(operators=dict(self.ops, gaps=["oc_property_unresolved"])),
            dict(operators=self.ops, operator_gap="limit"),
            dict(operators=self.ops, jbig2_lossy_substitution_risk=True),
        ]
        for field in self.ops.keys() - {"text_ops"}:
            sources.append(dict(operators={**self.ops, field: 1}))
        for source in sources:
            with self.subTest(source=source):
                rows, gaps = self.records(**source)
                self.assertEqual({row["text"] for row in rows}, {"public", "prior"})
                self.assertEqual({row["layer"] for row in rows}, {"hidden"})
                self.assertEqual([row["number"] for row in rows], [1, 2])
                self.assertIn("native_visibility_unresolved", gaps)

    def test_operator_scan_preserves_verified_visible_text(self):
        rows, gaps = self.records(operators=self.ops)
        self.assertEqual([row["layer"] for row in rows], ["visible", "hidden"])
        self.assertNotIn("native_visibility_unresolved", gaps)

    def test_local_renderer_only_snapshot_preserves_raw_layers(self):
        rows, _ = self.records()
        self.assertEqual([row["layer"] for row in rows], ["visible", "hidden"])

    def test_hidden_oc_cannot_take_native_only_fast_path(self):
        self.assert_raster_required(operators=dict(self.ops, hidden_oc_text_ops=1))

    def test_incomplete_page_cannot_take_native_only_fast_path(self):
        self.assert_raster_required(operators=self.ops, page_metadata_incomplete=True)
        self.assert_raster_required(operators=self.ops, images=[[4, 0]])

    def assert_raster_required(self, **source):
        text = "A readable sentence with ordinary words about an open document. Hidden example."
        meta = dict(
            geometry=dict(object=[1, 0], unit=1, rotate=0, crop=[0, 0, 100, 100]),
            native=dict(visible=text, hidden="", glyphs=[]),
            ink_check=dict(mismatch_ratio=0.0),
            raster=[],
        )
        request = dict(page=1, object=[1, 0], rotate=0, images=[]) | source
        with (
            patch.object(page_pipeline.worker, "inventory", return_value={"pages": 1, "renderer": 1, "gaps": []}),
            patch.object(page_pipeline.worker, "render", return_value=(meta, Image.new("RGB", (100, 100), "white"))),
        ):
            result = page_pipeline.observe_page(Path("fixture.pdf"), request)
        self.assertNotEqual(result.status, "NATIVE_ONLY")
        self.assertIn("native_visibility_unresolved", result.records[0]["gaps"])
        self.assertEqual(result.records[1]["layer"], "hidden")
        self.assertEqual(result.records[1]["text"], text)
