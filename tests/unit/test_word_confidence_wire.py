"""Word confidence units at the actual page observation boundary."""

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

        def with_seal(*args, **kwargs):
            page = page_prep.ocr_prepared_page(*args, **kwargs)
            page["seal_candidates"] = [SimpleNamespace(bbox=(10, 10, 20, 20), chromatic_ratio=0.25, confidence=0.90)]
            return page

        with (
            patch.object(page_pipeline, "ocr_prepared_page", side_effect=with_seal),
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
                self.assertEqual(records[1]["kind"], "seal" if version == 2 else "word")
                first_line = next(r for r in records if r["kind"] == "line")
                self.assertEqual(first_line["words"], [3, 4, 5, 6] if version == 2 else [2, 3, 4, 5])
                self.assertEqual(
                    [r["confidence"] for r in records if r["kind"] == "word"], [0, 0.005, 0.94, 1] * 2 + [0.755, 0.755]
                )

    def test_low_percentages_reach_cell_region_and_critic_as_fractions(self):
        from adapters.ocr.service import model_runtime

        def observe(percent, version):
            def modes(_path, _n, _preview, _request, _region, rows, readings, *_args, **_kwargs):
                word = dict(kind="word", profile="prepared", text="value", confidence=percent)
                cell = dict(kind="cell", readings={"prepared": dict(text="value", words=[2])})
                rows.extend([word, cell])
                readings["prepared"] = [word]
                return dict(correction_cw=None, status="OK"), None, None, False

            with (
                patch.object(page_pipeline.worker, "inventory", return_value={"pages": 1, "renderer": 1, "gaps": []}),
                patch.object(page_pipeline.worker, "render", return_value=({}, None)),
                patch.object(page_pipeline, "_run_page_modes", side_effect=modes),
                patch.object(model_runtime, "_score_cells_with_critic_cpu", return_value={}) as critic,
            ):
                rows = page_pipeline.observe_page(Path("fixture.pdf"), dict(page=1), wire_version=version).records
                meta = model_runtime._cell_meta_from_words(rows[2], critic.call_args.args[2])
                return [r["confidence"] for r in rows] + [meta["ctc_stats"]["mean_confidence"]]

        for version in (1, 2):
            for percent, expected in (("0.5", 0.005), ("1", 0.01), ("94", 0.94)):
                with self.subTest(version=version, percent=percent):
                    self.assertEqual(observe(percent, version), [expected] * 4)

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
                    rows = [dict(kind="word", confidence=value)]
                    if percent:
                        ObservationWireCodec.local_word_fractions(rows)
                    else:
                        ObservationWireCodec.encode_records(rows)

    def test_v1_renumbers_cell_and_line_refs_even_when_old_number_points_to_valid_word(self):
        def hit(text):
            return dict(kind="word", profile="prepared", text=text, confidence=0.9)

        rows = [
            dict(kind="region"),
            dict(kind="seal"),
            hit("first"),
            hit("second"),
            dict(kind="seal"),
            hit("last"),
            dict(kind="line", profile="prepared", words=[3, 6]),
            dict(kind="cell", readings={"prepared": dict(words=[3, 6], text="first last")}),
        ]
        for version in (1, 2):
            encoded = ObservationWireCodec.encode_records(rows, version=version)
            ObservationWireCodec.validate_word_refs(encoded)
            line = encoded[-2]["words"]
            self.assertEqual(line, encoded[-1]["readings"]["prepared"]["words"])
            self.assertEqual([encoded[i - 1]["text"] for i in line], ["first", "last"])
        self.assertEqual(rows[-2]["words"], [3, 6])
        self.assertEqual(rows[-1]["readings"]["prepared"]["words"], [3, 6])

    def test_v1_refuses_references_to_dropped_future_or_foreign_rows(self):
        for ref in (2, 4, True, 3):
            rows = [
                dict(kind="region"),
                dict(kind="seal"),
                dict(kind="word", profile="ocr", confidence=0.9),
                dict(kind="line", profile="prepared", words=[ref]),
            ]
            with self.assertRaisesRegex(ValueError, "word_ref"):
                ObservationWireCodec.encode_records(rows, version=1)
