"""Word confidence units at the actual page observation boundary."""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from unittest.mock import patch

from jsonschema import Draft202012Validator
from PIL import Image, ImageDraw

from adapters.ocr.contracts import ObservationWireCodec
from adapters.ocr.service import page_pipeline, page_prep
from adapters.wire import encode

ROOT = Path(__file__).resolve().parents[2]


class WordConfidenceTests(unittest.TestCase):
    def assert_wire(self, records, version):
        validator = Draft202012Validator(json.loads((ROOT / f"schemas/ocr/v{version}/observation.json").read_text()))
        ObservationWireCodec.validate_word_refs(records)
        for i, record in enumerate(json.loads(encode(records)), 1):
            validator.validate(
                dict(
                    v=version,
                    page=1,
                    row=i,
                    cells={},
                    strings={},
                    source_sha="a" * 64,
                    method="b" * 64,
                    observation=record,
                )
            )

    def test_observe_page_emits_word_fractions_in_both_versions(self):
        image = Image.new("RGB", (180, 120), "white")
        ImageDraw.Draw(image).rectangle((10, 10, 165, 90), outline="black", width=2)
        meta = {
            "geometry": {"object": [1, 0], "rotate": 0, "media": [0, 0, 180, 120], "crop": [0, 0, 180, 120], "unit": 1},
            "native": {"visible": "", "hidden": "", "glyphs": []},
            "raster": [],
        }
        words = [
            dict(
                text="test",
                confidence=c,
                block=1,
                paragraph=1,
                line=1,
                quad=[[x, 30], [x + 20, 30], [x + 20, 60], [x, 60]],
            )
            for x, c in zip((10, 40, 70, 100), (0, 0.5, 94, 100), strict=True)
        ]
        pt = [[0, 0], [1, 0], [1, 1], [0, 1]]
        cells = [
            dict(kind="word", profile=name, text="cell", confidence="75.5", px=pt, pdf_mpt=pt)
            for name in ("cell_line", "cell_block")
        ]
        with (
            patch.object(page_pipeline.worker, "inventory", return_value={"pages": 1, "renderer": 1, "gaps": []}),
            patch.object(page_pipeline.worker, "render", return_value=(meta, image)),
            patch.object(page_prep.worker, "rasterize", return_value=image),
            patch.object(page_prep.worker, "tesseract", return_value=words),
            patch.object(page_pipeline, "table", return_value=cells),
        ):
            for version in (1, 2):
                result = page_pipeline.observe_page(
                    Path("fixture.pdf"), dict(page=1, object=[1, 0], rotate=0, images=[]), wire_version=version
                )
                self.assertEqual(result.status, "OK")
                records = result.records
                self.assert_wire(records, version)
                self.assertEqual(
                    [r["confidence"] for r in records if r["kind"] == "word"], [0, 0.005, 0.94, 1] * 2 + [0.755, 0.755]
                )

    def test_normalized_values_and_historical_decode_unchanged(self):
        rows = [{"kind": "word", "confidence": x} for x in (0, 0.005, 0.5, 1)]
        for version in (1, 2):
            self.assertEqual(ObservationWireCodec.encode_records(rows, version=version), rows)
            legacy = [{"kind": "word", "confidence": "99.9"}]
            self.assertEqual(ObservationWireCodec.decode_records(legacy, version=version), legacy)

    def test_invalid_word_confidences_are_refused(self):
        for percent in (False, True):
            for value in (
                True,
                None,
                "unknown",
                "NaN",
                "-Infinity",
                float("nan"),
                float("inf"),
                -1,
                101 if percent else 1.01,
            ):
                with self.subTest(percent=percent, value=value), self.assertRaisesRegex(ValueError, "word_confidence"):
                    ObservationWireCodec.encode_records([dict(kind="word", confidence=value)], word_percentages=percent)
