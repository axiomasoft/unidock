"""Cross-check geometric OCR repeats without using strings from the PDF as output."""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from jsonschema import Draft202012Validator
from PIL import Image, ImageDraw

from adapters.ocr.contracts import ObservationWireCodec
from adapters.ocr.service import page_pipeline, page_prep


def prepared(*, visible="", hidden="", suspicious=False):
    image = Image.new("L", (500, 150), 255)
    draw = ImageDraw.Draw(image)
    for x in (100, 130, 160, 190):
        draw.rectangle((x, 50, x + 19, 97), fill=0)
    return SimpleNamespace(
        rectified=image,
        deskewed=image,
        dpi=150,
        q_eff=0,
        turn_cw=0,
        geometry={"rotate": 0},
        meta={"native": {"visible": visible, "hidden": hidden, "glyph_count": len(visible + hidden)}, "raster": []},
        trust=SimpleNamespace(suspicious_text_layer=suspicious),
        scale_conflict=False,
    )


def word(text, confidence, dpi=150):
    quad = [[round(x * dpi / 150), round(y * dpi / 150)] for x, y in [(100, 50), (210, 50), (210, 98), (100, 98)]]
    return {"text": text, "confidence": confidence, "quad": quad, "line": 1, "paragraph": 1, "block": 1}


class ScaleReprobeTests(unittest.TestCase):
    def assert_region_wire(self, region, gaps, rows, status):
        region.update(kind="region", engine="ocr", weights="a" * 64, gaps=gaps, status=status)
        for version in (1, 2):
            records = ObservationWireCodec.encode_records(
                ObservationWireCodec.local_word_fractions(rows), version=version
            )
            ObservationWireCodec.validate_word_refs(records)
            root = Path(__file__).resolve().parents[2]
            schema = json.loads((root / f"schemas/ocr/v{version}/observation.json").read_text())
            for row, record in enumerate(records, 1):
                Draft202012Validator(schema).validate(
                    dict(
                        v=version,
                        page=1,
                        row=row,
                        cells={},
                        strings={},
                        source_sha="b" * 64,
                        method="c" * 64,
                        observation=record,
                    )
                )
            self.assertEqual(records[0]["gaps"], gaps)

    def run_reads(self, prep, first, left, right):
        reads = iter([[first], [left], [right]])
        with (
            patch.object(page_prep.worker, "tesseract", side_effect=reads) as tess,
            patch.object(page_prep, "_probe_vertical_orientation", return_value=None),
        ):
            result = page_prep._run_prepared_ocr_with_reprobe(prep, paragraphs=True)
        self.assertEqual(tess.call_count, 3)
        return result, tess.call_args_list

    def test_scan_requires_two_stronger_matching_reprobes_and_reuses_original_coordinates(self):
        prep = prepared()
        first = word("0168", 74)
        result, calls = self.run_reads(prep, first, word("016", 91, 72), word("016", 96, 100))
        self.assertEqual([x.args[1] for x in calls], [150, 72, 100])
        self.assertEqual([x.kwargs["psm"] for x in calls], [3, 3, 3])
        self.assertEqual(result[0]["text"], "016")
        self.assertEqual(result[0]["quad"], first["quad"])
        self.assertEqual(result[0]["confidence"], 91)
        self.assertFalse(prep.scale_conflict)

    def test_hidden_never_supplies_a_word(self):
        prep = prepared(visible="text", hidden="hidden")
        result, _ = self.run_reads(prep, word("teit", 70), word("text", 91, 72), word("text", 90, 100))
        self.assertEqual([w["text"] for w in result], ["text"])
        self.assertEqual(prep.meta["native"]["hidden"], "hidden")

    def test_conflicting_readings_do_not_fall_back_to_unverified_words(self):
        shifted = word("text", 96, 100)
        shifted["quad"] = [[x + 120, y] for x, y in shifted["quad"]]
        for other in (word("other", 96, 100), word("text", 40, 100), word("text", "79.9999999999999999", 100), shifted):
            prep = prepared(visible="text", hidden="other")
            result, _ = self.run_reads(prep, word("teit", 70), word("text", 93, 72), other)
            self.assertEqual(result, [])
            self.assertTrue(prep.scale_conflict)

    def test_suspicious_layer_keeps_existing_psm_retries(self):
        prep = prepared(visible="text", suspicious=True)
        result, calls = self.run_reads(prep, *[word("image", 95) for _ in range(3)])
        self.assertEqual([x.kwargs["psm"] for x in calls], [3, 6, 11])
        self.assertEqual(result[0]["text"], "image")

    def test_native_does_not_override_disagreement_or_promote_hidden_text(self):
        prep = prepared(visible="visible", hidden="hidden")
        result, _ = self.run_reads(prep, word("teit", 70), word("hidden", 93, 72), word("hidden", 92, 100))
        self.assertEqual(result, [])
        self.assertTrue(prep.scale_conflict)

    def test_gap_survives_observation_without_reinstating_disputed_words(self):
        region = {"profiles": {}}
        request = {"object": [1, 0], "rotate": 0, "images": []}
        page = {
            "geometry": {**request, "crop": [0, 0, 500, 150], "unit": 1},
            "native": {"visible": "", "hidden": "", "glyphs": []},
            "images": [],
            "inverse": [1, 0, 0, 1, 0, 0],
            "words": [],
            "scale_conflict": True,
            "pure_vector_no_text": True,
        }
        rows, readings, gaps = [region], {}, []
        with (
            patch.object(page_pipeline, "prepare_page_raster", return_value=(object(), None)),
            patch.object(page_pipeline, "ocr_prepared_page", return_value=page) as run,
        ):
            primary, *_ = page_pipeline._run_page_modes(
                Path("example.pdf"), 1, None, request, region, rows, readings, gaps
            )
        self.assertEqual(run.call_count, 1)
        self.assertEqual(page_pipeline._resolve_region_status(primary, readings, gaps), "OCR_EMPTY")
        self.assertEqual(gaps, ["prepared_layers_unresolved"])
        self.assertEqual(rows, [region])
        self.assertFalse(readings)
        self.assert_region_wire(region, gaps, rows, "OCR_EMPTY")

    def test_conflicting_second_profile_does_not_replace_verified_words(self):
        region = {"profiles": {}}
        request = {"object": [1, 0], "rotate": 0, "images": []}
        base = {
            "geometry": {**request, "crop": [0, 0, 500, 150], "unit": 1},
            "native": {"visible": "observed", "hidden": "private", "glyphs": []},
            "images": [],
            "inverse": [1, 0, 0, 1, 0, 0],
            "correction_cw": 0,
            "dpi": 150,
            "scale_verified": True,
        }
        prepared_word = word("observed", 94)
        prepared_word["pdf_pt"] = prepared_word["quad"]
        first = {**base, "words": [prepared_word]}
        second = {**base, "words": [word("other", 55)]}
        rows, readings, gaps = [region], {}, []
        with (
            patch.object(page_pipeline, "prepare_page_raster", return_value=(object(), None)),
            patch.object(page_pipeline, "ocr_prepared_page", side_effect=[first, second]),
        ):
            page_pipeline._run_page_modes(Path("example.pdf"), 1, None, request, region, rows, readings, gaps)
        self.assertEqual(gaps, ["hidden_layer", "ocr_layers_unresolved"])
        self.assertEqual(list(readings), ["prepared"])
        self.assert_region_wire(region, gaps, rows, "OK")
        self.assertEqual([row["text"] for row in rows if row.get("kind") == "word"], ["observed"])

    def test_clean_structural_text_and_scans_are_eligible_for_confirmation(self):
        from tests.unit.test_preview_scale import scan_metadata, structural_operators

        for prep, meta in (
            (prepared(visible="text"), {"operators": structural_operators(text_ops=1)}),
            (prepared(), scan_metadata()),
            (self.quarantined(), {}),
        ):
            prep.meta.update(meta)
            result, calls = self.run_reads(prep, word("teit", 70), word("text", 91, 72), word("text", 93, 100))
            self.assertEqual([x.args[1] for x in calls], [150, 72, 100])
            self.assertEqual(result[0]["text"], "text")
            self.assertTrue(prep.scale_verified)

    def quarantined(self, **overrides):
        from tests.unit.test_preview_scale import structural_operators

        prep = prepared(hidden="absolutely unrelated")
        ops = structural_operators(text_ops=2, invisible_text_ops=1, tr3_class="hidden_text_injection")
        ops.update(overrides)
        prep.meta["operators"] = ops
        return prep

    def test_quarantined_native_is_never_used_as_corroboration(self):
        prep = self.quarantined()
        result, _ = self.run_reads(prep, word("other", 60), word("text", 93, 72), word("other", 92, 100))
        self.assertEqual(result, [])
        self.assertTrue(prep.scale_conflict)
        self.assertEqual(prep.meta["native"]["visible"], "")
        self.assertEqual(prep.meta["native"]["hidden"], "absolutely unrelated")

    def test_only_corroborated_raster_can_rejoin_a_split_word(self):
        for shift in (0, 160):
            prep = self.quarantined()
            first, second = word("st", 53), word("ep", 65)
            first["quad"] = [[min(x, 150) + shift, y] for x, y in first["quad"]]
            second["quad"] = [[max(x, 160) + shift, y] for x, y in second["quad"]]
            responses = [[first, second], [word("step", 93, 72)], [word("step", 92, 100)]]
            with (
                patch.object(page_prep.worker, "tesseract", side_effect=responses),
                patch.object(page_prep, "_probe_vertical_orientation", return_value=None),
            ):
                result = page_prep._run_prepared_ocr_with_reprobe(prep, paragraphs=True)
            self.assertEqual([w["text"] for w in result], [] if shift else ["step"])
            self.assertEqual(prep.scale_conflict, bool(shift))

    def test_mixed_uncertain_or_incomplete_operators_keep_standard_retries(self):
        for overrides in (
            {"text_ops": 1},
            {"tr3_class": "unknown"},
            {"gaps": ["limit"]},
            {"clip_text_ops": 1},
            {"low_contrast_text_ops": 1},
            {"invisible_text_ops": False},
            {"unknown": True},
            {"image_ops": 1},
            {"vector_ops": True},
            {"text_ops": 3},
        ):
            prep = self.quarantined(**overrides)
            _, calls = self.run_reads(prep, *[word("image", 65) for _ in range(3)])
            self.assertEqual([x.kwargs["psm"] for x in calls], [3, 6, 11])

    def test_missing_or_unreliable_transport_metadata_does_not_enable_standalone_checks(self):
        from adapters.ocr.geometry.preview_scale import ScaleSource, scale_source
        from tests.unit.test_preview_scale import scan_metadata

        valid = dict(method="f" * 64, images=[[4, 0]], operators=scan_metadata()["operators"])
        for request, source in (
            ({}, ScaleSource.RENDER_ONLY),
            (valid, ScaleSource.FULL_PAGE_SCAN),
            ({"method": "f" * 64}, None),
            (dict(valid, operators=[]), None),
            (dict(valid, images=[]), None),
            (dict(valid, operator_gap="limit"), None),
            (dict(valid, page_metadata_incomplete=True), None),
            (dict(valid, jbig2_lossy_substitution_risk=True), None),
        ):
            meta = prepared().meta
            meta["geometry"] = scan_metadata()["geometry"]
            page_pipeline._attach_structure(meta, request, [])
            self.assertEqual(scale_source(meta), source)

    def test_quarantined_primary_conflict_cannot_override_a_confident_or_invalid_reading(self):
        for confidence in (80, "invalid"):
            prep = self.quarantined()
            result, _ = self.run_reads(prep, word("other", confidence), word("text", 93, 72), word("text", 92, 100))
            self.assertEqual(result, [])
            self.assertTrue(prep.scale_conflict)

    def test_quarantined_needs_one_band_of_ink(self):
        prep = self.quarantined()
        draw = ImageDraw.Draw(prep.rectified)
        draw.rectangle((100, 100, 209, 147), fill=0)
        _, calls = self.run_reads(prep, *[word("image", 65) for _ in range(3)])
        self.assertEqual([x.kwargs["psm"] for x in calls], [3, 6, 11])
