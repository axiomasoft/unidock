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
