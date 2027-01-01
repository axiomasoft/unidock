"""Tests for reference-snapshot/1, silver->gold, and two-level comparator."""

from __future__ import annotations

import copy
import unittest
from pathlib import Path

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
                                {
                                    "row": 0,
                                    "col": 0,
                                    "rowspan": 1,
                                    "colspan": 1,
                                    "text": "Щит 600×400",
                                    "critical": False,
                                },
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
                validate_family_splits(
                    [
                        _sample_snapshot("s1", "fam_a", "train"),
                        _sample_snapshot("s3", "fam_a", "holdout"),
                    ]
                )

    def test_silver_to_gold_promotion_and_discrepancy_blocking(self) -> None:
        pipeline = SilverToGoldPipeline()
        silver = pipeline.build_silver(
            snapshot_id="s1",
            source_sha="a" * 64,
            family_id="fam_a",
            cohort="train",
            pages=_sample_snapshot()["pages"],
        )
        checked = pipeline.promote(
            silver,
            reference_boxes_by_page={1: [(12, 12, 198, 38), (42, 82, 498, 218)]},
        )
        self.assertEqual(checked["status"], "silver")
        self.assertEqual(checked["provenance"]["auto_audit"], "clean")
        self.assertFalse(checked["provenance"]["human_verified"])

        # Arithmetic error blocks promotion to gold_verified.
        bad = copy.deepcopy(silver)
        bad["pages"][0]["blocks"][2]["numeric_checks"][0]["total"] = "9999,00"
        disputed = pipeline.promote(bad)
        self.assertEqual(disputed["status"], "disputed")
        self.assertEqual(disputed["provenance"]["discrepancies"][0]["type"], "decimal_mismatch")

        # Explicit allow_with_discrepancies permits approval even without notes, while default still fails closed.
        from tools.eval.snapshots import approve_snapshot

        with self.assertRaisesRegex(ValueError, "cannot_approve_with_discrepancies"):
            approve_snapshot(disputed, reviewer="alice", review_scope="individual")
        approved_disc = approve_snapshot(
            disputed, reviewer="alice", review_scope="individual", notes="", allow_with_discrepancies=True
        )
        self.assertEqual(approved_disc["status"], "gold_verified")
        self.assertTrue(approved_disc["provenance"]["human_verified"])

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

        # Non-critical table cell wording difference goes to gray_zone / Level-2 arbiter.
        cell_gray = copy.deepcopy(actual)
        cell_gray["pages"][0]["blocks"][0]["table"]["cells"][0]["text"] = "Щит 600х400"
        calls.clear()
        report5 = cmp.compare(expected, cell_gray)
        self.assertTrue(report5.passed)
        self.assertEqual(report5.arbiter_calls, 1)
        self.assertEqual(len(report5.layout_equivalent), 1)
        self.assertEqual(report5.layout_equivalent[0]["coord"], [0, 0])

        # Duplicate table cell coordinates fail deterministically.
        dup_cell = copy.deepcopy(actual)
        dup_cell["pages"][0]["blocks"][0]["table"]["cells"].append(
            {"row": 0, "col": 0, "rowspan": 1, "colspan": 1, "text": "dup", "critical": False}
        )
        report6 = cmp.compare(expected, dup_cell)
        self.assertFalse(report6.passed)
        self.assertTrue(any(d["reason"] == "duplicate_cell_coord" for d in report6.topology_diffs))

        # Prose table summary caption vs "table RxC" does not false-positive when cells match.
        prose_exp = copy.deepcopy(expected)
        prose_act = copy.deepcopy(actual)
        prose_exp["pages"][0]["blocks"][2]["text"] = "Total table summary: 1200,50"
        prose_act["pages"][0]["blocks"][0]["text"] = "table 1x2"
        report7 = cmp.compare(prose_exp, prose_act)
        self.assertTrue(report7.passed)
        self.assertFalse(report7.veto_vector["key_bound_exact_decimal"])

        # Cell-level numeric mismatch still fails even when table has a prose summary caption.
        prose_bad_cell = copy.deepcopy(prose_act)
        prose_bad_cell["pages"][0]["blocks"][0]["table"]["cells"][1]["text"] = "120,50"
        report8 = cmp.compare(prose_exp, prose_bad_cell)
        self.assertFalse(report8.passed)
        self.assertTrue(report8.veto_vector["key_bound_exact_decimal"])

    def test_snapshot_archive_guards_and_strict_silver_to_gold_audit(self) -> None:
        from tools.eval.silver_to_gold import _parse_decimal, audit_geometry, audit_table_decimals

        with Scratch() as tmp:
            archive = Path(tmp) / "refs"
            save_snapshot(archive, _sample_snapshot("s1", "fam_a", "train"))
            with self.assertRaisesRegex(ValueError, "unsafe_snapshot_id"):
                save_snapshot(archive, _sample_snapshot("../escape", "fam_a", "train"))
            # Rogue unlisted JSON must fail load_archive.
            (archive / "rogue.json").write_text("{}", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "snapshot manifest mismatch"):
                load_archive(archive)

        # _parse_decimal uses fullmatch so malformed numeric strings fail closed.
        self.assertIsNone(_parse_decimal("12.34.56"))
        self.assertIsNone(_parse_decimal("10abc20"))
        # Exact Decimal sum catches sub-cent drift without rounding to 0.01.
        pages_sum_bad = [
            {
                "page": 1,
                "blocks": [
                    {
                        "block_id": "t1",
                        "numeric_checks": [{"kind": "sum", "terms": ["0.004", "0.004"], "total": "0.009"}],
                    }
                ],
            }
        ]
        self.assertEqual(len(audit_table_decimals(pages_sum_bad)), 1)
        # audit_geometry catches both a missed small box (despite high set_IoU) and missing page.
        geom_pages = [
            {
                "page": 1,
                "blocks": [{"block_id": "b1", "bbox": [0, 0, 100, 100]}],
            }
        ]
        geom_issues = audit_geometry(
            geom_pages,
            {
                1: [(0, 0, 100, 100), (150, 150, 160, 160)],
                2: [(10, 10, 50, 50)],
            },
            min_set_iou=0.5,
        )
        issue_types = {i["type"] for i in geom_issues}
        self.assertIn("missed_reference_region", issue_types)
        self.assertIn("missing_page", issue_types)

    def test_cross_family_poll_and_swap_ab_escalation(self) -> None:
        from tools.eval.comparator import CrossFamilyArbiter, PollArbiter

        with self.assertRaisesRegex(ValueError, "cross_family_judge_violation"):
            CrossFamilyArbiter("fam-a", "fam-a", lambda _: "layout_equivalent")
        with self.assertRaisesRegex(ValueError, "judge_temperature_must_be_zero"):
            CrossFamilyArbiter("fam-a", "fam-b", lambda _: "layout_equivalent", temperature=0.3)

        j1 = CrossFamilyArbiter("fam-x", "cand", lambda _: "layout_equivalent")
        j2 = CrossFamilyArbiter("fam-y", "cand", lambda _: "layout_equivalent")
        j3 = CrossFamilyArbiter("fam-z", "cand", lambda _: "semantic_loss")
        poll = PollArbiter((j1, j2, j3))
        expected = _sample_snapshot()
        actual = copy.deepcopy(expected)
        actual["pages"][0]["blocks"][1]["text"] = "Alt sidebar wording"
        rep = TwoLevelComparator(arbiter=poll).compare(expected, actual)
        self.assertTrue(rep.passed)
        self.assertEqual(rep.swap_ab_checks, 1)
        self.assertEqual(rep.arbiter_raw_invocations, 2)

        # Position-flipping judge must escalate to human_escalation (fail-closed).
        flipper = CrossFamilyArbiter(
            "fam-flip",
            "cand",
            lambda item: "layout_equivalent" if item.get("pair_order") == "AB" else "semantic_loss",
        )
        rep_flip = TwoLevelComparator(arbiter=flipper).compare(expected, actual)
        self.assertFalse(rep_flip.passed)
        self.assertEqual(len(rep_flip.human_escalations), 1)

    def test_compressed_grouped_archive_and_guards(self) -> None:
        from tools.eval.snapshots import load_snapshot, reserved_families, write_sha256sums

        with Scratch() as tmp:
            archive = Path(tmp) / "refs"
            p1 = save_snapshot(
                archive,
                _sample_snapshot("DOC-1", "fam_x", "validation"),
                compressed=True,
                subdir="common",
                update_manifest=False,
            )
            p2 = save_snapshot(
                archive,
                _sample_snapshot("DOC-2", "fam_y", "validation"),
                compressed=True,
                subdir="estimates",
                update_manifest=False,
            )
            self.assertEqual(p1.name, "DOC-1.snapshot.json.gz")
            self.assertEqual(p2.name, "DOC-2.snapshot.json.gz")
            # Deterministic gzip output
            raw1 = p1.read_bytes()
            save_snapshot(
                archive,
                _sample_snapshot("DOC-1", "fam_x", "validation"),
                compressed=True,
                subdir="common",
                update_manifest=False,
            )
            self.assertEqual(p1.read_bytes(), raw1)

            write_sha256sums(archive, recursive=True)
            loaded = load_archive(archive, recursive=True)
            self.assertEqual([s["snapshot_id"] for s in loaded], ["DOC-1", "DOC-2"])
            self.assertEqual(reserved_families(loaded), frozenset({"fam_x", "fam_y"}))

            with self.assertRaisesRegex(ValueError, "unsafe_subdir"):
                save_snapshot(
                    archive,
                    _sample_snapshot("DOC-3", "fam_z", "validation"),
                    compressed=True,
                    subdir="../escape",
                )

            # Corrupt gzip rejected cleanly
            bad_gz = archive / "common" / "BAD.snapshot.json.gz"
            bad_gz.write_bytes(b"not-a-gzip")
            write_sha256sums(archive, recursive=True)
            with self.assertRaisesRegex(ValueError, "corrupt_gzip_snapshot"):
                load_snapshot(bad_gz)

            # Unlisted file rejected cleanly
            bad_gz.unlink()
            write_sha256sums(archive, recursive=True)
            (archive / "estimates" / "ROGUE.snapshot.json.gz").write_bytes(raw1)
            with self.assertRaisesRegex(ValueError, "snapshot manifest mismatch"):
                load_archive(archive, recursive=True)


if __name__ == "__main__":
    unittest.main()
