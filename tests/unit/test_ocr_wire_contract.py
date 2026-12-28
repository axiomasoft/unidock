"""Roundtrip and schema contract tests for ObservationWireCodec (ocr/1 <-> ocr/2) and Table."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from jsonschema import Draft202012Validator

from adapters.host.projections.tables import Table
from adapters.ocr.contracts import (
    ArbitratedReading,
    ObservationWireCodec,
    VerificationReceipt,
)

ROOT = Path(__file__).resolve().parents[2]
OBS_V2_SCHEMA = Draft202012Validator(json.loads((ROOT / "schemas/ocr/v2/observation.json").read_text(encoding="utf-8")))


def _sample_records() -> list[dict]:
    pt = [[0, 0], [10000, 0], [10000, 5000], [0, 5000]]
    receipt = VerificationReceipt(
        verifier="second_voice_eslav",
        verified=True,
        reason="ctc_margin_ok",
        before_text="10,0?",
        after_text="10,05",
        confidence=0.97,
    )
    arb = ArbitratedReading(
        winner="eslav",
        text="10,05",
        method="verified_repair",
        resolved_conflict=True,
        raw_conflict=True,
        value_state="present",
        confidence=0.97,
        receipt=receipt,
    )
    return [
        {
            "kind": "region",
            "object": [1, 0],
            "rotate": 0,
            "crop": ["0", "0", "595", "842"],
            "unit": "1",
            "profiles": {"ocr": {"correction": 0}, "prepared": {"correction": 0}},
            "gaps": [],
            "engine": "tesseract",
            "weights": "a" * 64,
        },
        {"kind": "word", "profile": "ocr", "text": "10,05", "confidence": 0.91, "px": pt, "pdf_mpt": pt},
        {"kind": "word", "profile": "prepared", "text": "10,0?", "confidence": 0.60, "px": pt, "pdf_mpt": pt},
        {"kind": "seal", "pdf_mpt": pt, "chromatic_ratio": 0.28, "confidence": 0.92},
        {
            "kind": "table",
            "table_id": 0,
            "x": [0, 100],
            "y": [0, 50],
            "inverse": ["1", "0", "0", "1", "0", "0"],
            "deskew_ccw": "0",
            "row_groups": [],
            "products": [],
        },
        {
            "kind": "cell",
            "table_id": 0,
            "rows": [0, 1],
            "columns": [0, 1],
            "box": [0, 0, 100, 50],
            "pdf_mpt": pt,
            "readings": {
                "ocr": {"words": [2], "text": "10,05"},
                "prepared": {"words": [3], "text": "10,0?"},
                "eslav": {"words": [], "text": "10,05", "confidence": 0.97},
                "cell_symbol": {"words": [], "text": "10,05"},
            },
            "resolution": arb.to_resolution_dict(),
            "alternatives": [],
            "conflict": False,
        },
        {
            "kind": "table",
            "table_id": 1,
            "x": [0, 100],
            "y": [60, 110],
            "inverse": ["1", "0", "0", "1", "0", "0"],
            "deskew_ccw": "0",
            "row_groups": [],
            "products": [],
        },
        {
            "kind": "cell",
            "table_id": 1,
            "rows": [0, 1],
            "columns": [0, 1],
            "box": [0, 60, 100, 110],
            "pdf_mpt": pt,
            "readings": {"ocr": {"words": [2], "text": "10,05"}},
            "alternatives": [],
            "conflict": False,
        },
    ]


def _wrap_items(records: list[dict], *, version: int) -> list[dict]:
    items = []
    for idx, rec in enumerate(records, 1):
        items.append(
            {
                "address": {
                    "space": "local",
                    "rev": "r1",
                    "snap": "s1",
                    "part": "ocr1",
                    "ref": f"ocr1-row{idx}",
                    "selector": {"kind": "record", "path": [str(idx)]},
                },
                "value": {
                    "v": version,
                    "page": 1,
                    "row": idx,
                    "cells": {},
                    "strings": {},
                    "source_sha": "b" * 64,
                    "method": "c" * 64,
                    "observation": rec,
                },
            }
        )
    return items


class OcrWireContractTests(unittest.TestCase):
    def test_v2_encode_schema_and_roundtrip(self) -> None:
        raw = _sample_records()
        v2 = ObservationWireCodec.encode_records(raw, version=2)
        ObservationWireCodec.validate_word_refs(v2)
        for item in _wrap_items(v2, version=2):
            OBS_V2_SCHEMA.validate(item["value"])

        # Non-word-backed profiles live strictly in secondary_readings
        cell0 = v2[5]
        self.assertEqual(sorted(cell0["readings"].keys()), ["ocr", "prepared"])
        self.assertEqual(sorted(cell0["secondary_readings"].keys()), ["cell_symbol", "eslav"])
        self.assertEqual(cell0["resolution"]["winner"], "eslav")
        self.assertTrue(cell0["resolution"]["resolved_conflict"])

        merged = ObservationWireCodec.merged_cell_readings(cell0)
        self.assertEqual(sorted(merged.keys()), ["cell_symbol", "eslav", "ocr", "prepared"])

        # Multi-table projection with seal + resolved conflict suppression
        tbl = Table(_wrap_items(v2, version=2))
        self.assertEqual(len(tbl.tables), 2)
        self.assertEqual(len(tbl.seals), 1)
        all_rows = list(tbl.project_all(["ocr", "prepared"]))
        self.assertEqual(len(all_rows), 2)
        tid0, _origin0, reading0 = all_rows[0]
        self.assertEqual(tid0, 0)
        self.assertFalse(reading0.conflict)
        self.assertEqual(reading0.resolution["winner"], "eslav")

    def test_v1_strips_seal_secondary_and_resolution(self) -> None:
        raw = _sample_records()
        v1 = ObservationWireCodec.encode_records(raw, version=1)
        self.assertFalse(any(r["kind"] == "seal" for r in v1))
        ObservationWireCodec.validate_word_refs(v1)
        cell0 = next(r for r in v1 if r["kind"] == "cell")
        self.assertEqual(sorted(cell0["readings"].keys()), ["ocr", "prepared"])
        self.assertNotIn("secondary_readings", cell0)
        self.assertNotIn("resolution", cell0)
        self.assertNotIn("table_id", cell0)


if __name__ == "__main__":
    unittest.main()
