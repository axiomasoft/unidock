"""TASK-0016. Synthetic archives only, including the manual CLI path."""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from benchmarks.corpus import synthesize
from ops.scratch import Scratch
from tools.eval import snapshots


def _silver(key: str) -> dict:
    return {
        "schema": "reference-snapshot/1",
        "snapshot_id": key,
        "source_sha": "a" * 64,
        "family_id": key,
        "cohort": "validation",
        "status": "silver",
        "provenance": {"generator": "synthetic"},
        "pages": [{"page": 1, "width_mpt": 1, "height_mpt": 1, "blocks": []}],
    }


def _approved(key: str, scope: str | None = None) -> dict:
    snapshot = _silver(key)
    snapshot["status"] = "gold_verified"
    snapshot["provenance"].update(
        reviewer="tester", human_verified=True, reviewed_at="2026-01-02T03:04:05Z", review_notes="same note"
    )
    if scope is not None:
        snapshot["provenance"]["review_scope"] = scope
    return snapshot


class SnapshotReviewScopeTests(unittest.TestCase):
    def test_explicit_scope_filter_preserves_legacy_gate_and_never_guesses(self) -> None:
        legacy = _approved("legacy")
        batch = _approved("group", "batch")
        individual = _approved("single", "individual")
        forgeries = [_approved("a", "individual"), _approved("b", "batch"), _approved("c")]
        forgeries[0]["status"] = "silver"
        forgeries[1]["provenance"]["human_verified"] = False
        forgeries[2]["provenance"]["reviewer"] = " "
        archive = [legacy, batch, individual, *forgeries]
        self.assertEqual(snapshots.filter_approved_gold(archive), [legacy, batch, individual])
        for scope, wanted in (("unspecified", legacy), ("batch", batch), ("individual", individual)):
            self.assertEqual(snapshots.filter_approved_gold(archive, review_scope=scope), [wanted])
        self.assertNotIn("review_scope", legacy["provenance"])

    def test_invalid_scope_rejected_in_schema_filter_and_approval(self) -> None:
        with self.assertRaisesRegex(ValueError, "schema error"):
            snapshots.validate_snapshot(_approved("invalid", "unknown"))
        with self.assertRaises(ValueError):
            snapshots.filter_approved_gold([], review_scope="")
        with self.assertRaises(ValueError):
            snapshots.approve_snapshot(_silver("draft"), reviewer="tester", review_scope="unknown")

    def test_new_signatures_do_not_inherit_the_previous_scope(self) -> None:
        old = _approved("old", "individual")
        machine = snapshots.stamp_model_visa(old, model_id="test")
        self.assertEqual(machine["status"], "silver")
        self.assertNotIn("review_scope", machine["provenance"])
        new = snapshots.approve_snapshot(old, reviewer="new reviewer")
        self.assertEqual(new["provenance"]["review_scope"], "unspecified")
        self.assertEqual(old["provenance"]["review_scope"], "individual")

    def test_recheck_sample_is_bounded_reproducible_and_cohort_safe(self) -> None:
        rows = [_approved(f"sample-{n}", "batch") for n in range(5)] + [_silver("draft"), _approved("legacy")]
        report = snapshots.review_report(rows, recheck_per_scope=2)
        self.assertEqual(report, snapshots.review_report(reversed(rows), recheck_per_scope=2))
        self.assertEqual(report["counts"], {"individual": 0, "batch": 5, "unspecified": 1})
        self.assertEqual(report["recheck"]["unspecified"], ["legacy"])
        self.assertEqual(len(set(report["recheck"]["batch"])), 2)
        self.assertNotIn("tester", json.dumps(report))
        self.assertNotIn("draft", json.dumps(report))
        with self.assertRaises(ValueError):
            snapshots.review_report(rows, recheck_per_scope=-1)
        split = dict(_silver("other"), family_id="legacy", cohort="train")
        with self.assertRaisesRegex(ValueError, "family_split_leak"):
            snapshots.review_report([*rows, split])

    def test_cli_writes_scope_then_verifies_without_mutating_the_archive(self) -> None:
        meta = {"code": "fixture", "group": "test", "family": "fixture", "sha": "a" * 64}
        with (
            Scratch() as tmp,
            patch.object(synthesize, "scan", return_value=({}, None)),
            patch.object(synthesize, "documents", return_value=[meta]),
            redirect_stdout(io.StringIO()) as output,
        ):
            root = Path(tmp)
            path = snapshots.save_snapshot(root, _silver("fixture"), compressed=True, subdir="test")
            args = ["approve", "fixture", "--reviewer", "tester", "--review-scope", "batch", "--out", tmp]
            self.assertEqual(synthesize.main(args), 0)
            self.assertEqual(snapshots.load_snapshot(path)["provenance"]["review_scope"], "batch")
            before = path.read_bytes()
            self.assertEqual(synthesize.main(["verify", "--out", tmp, "--recheck-per-scope", "1"]), 0)
            self.assertEqual(before, path.read_bytes())
            self.assertEqual(snapshots.verify_sha256sums(root, recursive=True), 1)
            report = json.loads(output.getvalue().splitlines()[-1])
            self.assertEqual(report["counts"]["batch"], 1)
            self.assertEqual(report["recheck"]["batch"], ["fixture"])
