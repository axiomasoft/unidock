"""Only observed image invocations supply page placements, never the resource list."""

from unittest import TestCase

from adapters.ocr.service.image_placements import attach_raster
from adapters.ocr.service.page_pipeline import _append_primary_metadata


class PlacementTests(TestCase):
    def setUp(self):
        self.hit = dict(object=[3, 0], width=400, height=100, ordinal=1, ctm=[200, 0, 0, 50, 20, 70])
        self.geo = dict(unit=2, object=[1, 0], rotate=90, crop=[0, 0, 300, 400])

    def records(self, placements, failures=()):
        primary = dict(geometry=self.geo, native=dict(visible="", hidden="", glyphs=[]))
        request = dict(images=[[3, 0]], operators=dict(image_placements=placements, gaps=list(failures)))
        meta = dict(geometry=self.geo, raster=[])
        gaps, rows = [], []
        attach_raster(meta, request, gaps)
        primary["images"] = meta["raster"]
        _append_primary_metadata(primary, (meta, None), request, {}, rows, gaps)
        return rows, gaps

    def test_ctm_is_in_pdf_space_and_each_occurrence_is_separate(self):
        other = dict(self.hit, ordinal=3, ctm=[0, 200, -50, 0, 100, 100])
        rows, gaps = self.records([self.hit, other])
        self.assertEqual(gaps, [])
        self.assertEqual([r["ordinal"] for r in rows], [1, 3])
        self.assertEqual(rows[0]["image"], "3 0")
        self.assertEqual(rows[0]["size"], [400, 100])
        self.assertEqual(rows[0]["pdf_to_image"], ["1", "0", "0", "-1", "-40", "240"])
        self.assertEqual(rows[0]["pdf_mpt"], [[40000, 240000], [440000, 240000], [440000, 140000], [40000, 140000]])
        self.assertEqual(rows[1]["pdf_mpt"][0], [100000, 200000])

    def test_hidden_or_degenerate_has_no_fabricated_placement(self):
        rows, gaps = self.records([], ["image_placement_hidden"])
        self.assertFalse(rows)
        self.assertIn("image_placement_hidden", gaps)
        for change in (dict(ctm=[0] * 6), dict(ctm=[True] * 6), dict(width=0), dict(ordinal=0), dict(object=None)):
            with self.subTest(change=change):
                rows, gaps = self.records([dict(self.hit, **change)])
                self.assertFalse(rows)
                self.assertIn("image_placement_unresolved", gaps)
