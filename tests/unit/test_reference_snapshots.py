"""Tests for Stage 20.10: reference-snapshot/1, silver->gold, and two-level comparator."""
from __future__ import annotations

import copy
from pathlib import Path
import unittest

from ops.scratch import Scratch
from tools.eval.comparator import TwoLevelComparator
from tools.eval.silver_to_gold import SilverToGoldPipeline
from tools.eval.snapshots import load_archive, save_snapshot, validate_family_splits


def _sample_snapshot(snapshot_id: str = "snap_1", family_id: str = "fam_a", cohort: str = "train") -> dict:
    return {
        "schema": "reference-snapshot/1",
        "snapshot_id": snapshot_id,
        "source_sha": "a" * 64,
        "family_id": family_id,
        "cohort": cohort,
        "status": "silver",
        "provenance": {"generator": "agy-neon", "model": "neon", "discrepancies": []},
        "pages": [
            {
                "page": 1,
                "width_mpt": 595000,
                "height_mpt": 842000,
                "blocks": [
                    {
                        "block_id": "hdr1",
                        "role": "header",
                        "bbox": [10, 10, 200, 40],
                        "pdf_mpt": [10, 10, 200, 40],
                        "text": "Локальная смета № 1",
                        "visibility": "visible",
                        "criticality": "normal",
                    },
                    {
                        "block_id": "side1",
                        "role": "sidebar",
                        "bbox": [0, 100, 30, 300],
                        "text": "Инв. № подл.",
                        "visibility": "visible",
                        "criticality": "normal",
                    },
                    {
                        "block_id": "tbl1",
                        "role": "table",
                        "bbox": [40, 80, 500, 220],
                        "text": "1200,50",
                        "visibility": "visible",
                        "criticality": "critical",
                        "table": {
                            "rows": 1,
                            "cols": 2,
                            "cells": [
                                {"row": 0, "col": 0, "rowspan": 1, "colspan": 1, "text": "Щит 600×400", "critical": False},
                                {"row": 0, "col": 1, "rowspan": 1, "colspan": 1, "text": "1200,50", "critical": True},
                            ],
                        },
                        "numeric_checks": [{"kind": "product", "a": "2", "b": "600,25", "total": "1200,50"}],
                    },
                ],
            }
        ],
    }


class ReferenceSnapshotsTests(unittest.TestCase):
    def test_archive_sha256sums_and_family_split_guard(self) -> None:
        with Scratch() as tmp:
            archive = Path(tmp) / "refs"
            save_snapshot(archive, _sample_snapshot("s1", "fam_a", "train"))
            save_snapshot(archive, _sample_snapshot("s2", "fam_b", "holdout"))
            loaded = load_archive(archive)
            self.assertEqual(len(loaded), 2)
            with self.assertRaisesRegex(ValueError, "family_split_leak"):
                validate_family_splits([
                    _sample_snapshot("s1", "fam_a", "train"),
                    _sample_snapshot("s3", "fam_a", "holdout"),
                ])

    def test_silver_to_gold_promotion_and_discrepancy_blocking(self) -> None:
        pipeline = SilverToGoldPipeline()
        silver = pipeline.build_silver(
            snapshot_id="s1",
            source_sha="a" * 64,
            family_id="fam_a",
            cohort="train",
            pages=_sample_snapshot()["pages"],
        )
        gold = pipeline.promote(
            silver,
            reference_boxes_by_page={1: [(12, 12, 198, 38), (42, 82, 498, 218)]},
        )
        self.assertEqual(gold["status"], "gold_verified")

        # Arithmetic error blocks promotion to gold_verified.
        bad = copy.deepcopy(silver)
        bad["pages"][0]["blocks"][2]["numeric_checks"][0]["total"] = "9999,00"
        disputed = pipeline.promote(bad)
        self.assertEqual(disputed["status"], "disputed")
        self.assertEqual(disputed["provenance"]["discrepancies"][0]["type"], "decimal_mismatch")

    def test_comparator_order_independent_and_gray_zone_only_arbiter(self) -> None:
        expected = _sample_snapshot()
        actual = copy.deepcopy(expected)
        # Shuffle block order completely -> still 100% pass with 0 arbiter calls!
        actual["pages"][0]["blocks"].reverse()
        # Decimal format equivalence ("1200.50" == "1200,50").
        actual["pages"][0]["blocks"][0]["text"] = "1200.50"
        actual["pages"][0]["blocks"][0]["table"]["cells"][1]["text"] = "1200.50"

        calls: list[dict] = []
        cmp = TwoLevelComparator(arbiter=lambda item: (calls.append(item), "layout_equivalent")[1])
        report = cmp.compare(expected, actual)
        self.assertTrue(report.passed)
        self.assertEqual(report.arbiter_calls, 0)

        # Non-critical wording difference triggers Level-2 arbiter only once.
        gray = copy.deepcopy(actual)
        gray["pages"][0]["blocks"][1]["text"] = "Инв. номер подлинника"
        report2 = cmp.compare(expected, gray)
        self.assertTrue(report2.passed)
        self.assertEqual(report2.arbiter_calls, 1)
        self.assertEqual(len(report2.layout_equivalent), 1)

        # Critical numeric mismatch fails deterministically at Level 1.
        wrong_num = copy.deepcopy(actual)
        wrong_num["pages"][0]["blocks"][0]["table"]["cells"][1]["text"] = "120,50"
        report3 = cmp.compare(expected, wrong_num)
        self.assertFalse(report3.passed)
        self.assertEqual(len(report3.critical_mismatches), 1)

        # Table span topology mismatch fails deterministically.
        bad_span = copy.deepcopy(actual)
        bad_span["pages"][0]["blocks"][0]["table"]["cells"][0]["colspan"] = 2
        report4 = cmp.compare(expected, bad_span)
        self.assertFalse(report4.passed)
        self.assertEqual(len(report4.topology_diffs), 1)


if __name__ == "__main__":
    unittest.main()
