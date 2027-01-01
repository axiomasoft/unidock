"""TASK-0016. Synthetic archives only, including the manual CLI path."""

from __future__ import annotations

import fcntl
import hashlib
import io
import json
import os
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from benchmarks.corpus import synthesize
from benchmarks.ocr import matrix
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
    def test_only_individual_gold_passes_and_legacy_evidence_is_not_guessed(self) -> None:
        legacy = _approved("legacy")
        batch = _approved("group", "batch")
        individual = _approved("single", "individual")
        forgeries = [_approved("a", "individual"), _approved("b", "batch"), _approved("c")]
        forgeries[0]["status"] = "silver"
        forgeries[1]["provenance"]["human_verified"] = False
        forgeries[2]["provenance"]["reviewer"] = " "
        archive = [legacy, batch, individual, *forgeries]
        self.assertEqual(snapshots.filter_approved_gold(archive), [individual])
        report = snapshots.review_report(archive)
        self.assertEqual(report["gold_approved"], 1)
        self.assertEqual(report["historical_unspecified"], 1)
        self.assertEqual(report["counts"], {"individual": 1, "batch": 1, "unspecified": 1})
        for scope, wanted in (("unspecified", legacy), ("batch", batch), ("individual", individual)):
            self.assertEqual(
                snapshots.filter_approved_gold(archive, review_scope=scope), [wanted] if scope == "individual" else []
            )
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
        self.assertIsNone(machine["provenance"]["reviewer"])
        new = snapshots.approve_snapshot(machine, reviewer="new reviewer")
        self.assertEqual(new["status"], "silver")
        self.assertFalse(new["provenance"]["human_verified"])
        self.assertEqual(new["provenance"]["review_scope"], "unspecified")
        self.assertEqual(old["provenance"]["review_scope"], "individual")

    def test_only_personal_confirmation_can_promote(self) -> None:
        from tools.eval.silver_to_gold import SilverToGoldPipeline

        draft = _silver("fixture")
        for require in (False, True):
            auto = SilverToGoldPipeline().promote(draft, reviewer="tester", require_human_approval=require)
            self.assertEqual(auto["status"], "silver")
            self.assertFalse(auto["provenance"]["human_verified"])
            self.assertEqual(snapshots.filter_approved_gold([auto]), [])
        for scope in ("batch", "unspecified"):
            item = snapshots.approve_snapshot(draft, reviewer="tester", review_scope=scope)
            self.assertEqual(item["status"], "silver")
            self.assertFalse(item["provenance"]["human_verified"])
            self.assertNotIn("verification_visa", item["provenance"])
            self.assertEqual(snapshots.review_report([item])["counts"][scope], 1)
            self.assertEqual(snapshots.filter_approved_gold([item]), [])
        checked = snapshots.approve_snapshot(draft, reviewer="tester", review_scope="individual")
        self.assertEqual(snapshots.filter_approved_gold([checked]), [checked])
        self.assertEqual(draft["status"], "silver")

    def test_matrix_marks_every_unfiltered_run_as_preview_even_with_one_individual(self) -> None:
        rows = [_approved("one", "individual"), _approved("legacy"), _approved("group", "batch")]
        docs = [
            {"code": r["snapshot_id"], "format": "pdf", "sha": r["source_sha"], "family": r["family_id"]} for r in rows
        ]
        pages: dict[str, tuple[dict, list]] = {r["snapshot_id"]: ({}, r["pages"]) for r in rows}
        with (
            patch.object(matrix, "load_archive", return_value=rows),
            patch.object(matrix, "build_matrix_plan", return_value=[]),
            patch.object(matrix, "_load_critic", return_value=(None, {})),
            patch.object(matrix, "_probe_local_engines", return_value={}),
            patch.object(matrix, "scan", return_value=({}, None)),
            patch.object(matrix, "prepare", return_value=Path(".")),
            patch.object(matrix, "documents", return_value=docs),
            patch.object(matrix, "_run_pdf_pages_flat", return_value=pages) as observed,
            patch.object(matrix.ToolsConfig, "from_file"),
            patch.object(Path, "mkdir"),
            patch.object(Path, "write_text") as write,
            redirect_stdout(io.StringIO()),
        ):
            for flags in ([], ["--no-gold-only"], ["--allow-silver-preview"]):
                with self.subTest(flags=flags):
                    self.assertEqual(matrix.main(["--snapshots", ".", "--run-eval", *flags]), 0)
                    self.assertEqual(observed.call_args.args[0], docs if flags else docs[:1])
                    report = json.loads(write.call_args_list[-2].args[0])
                    self.assertEqual(report["gold_gate"]["gold_approved"], 1)
                    self.assertTrue(report["gold_gate"]["eligible_for_formal_eval"])
                    self.assertEqual(report["non_promotable_silver_preview"], bool(flags))
                    self.assertEqual(report["gold_only"], not flags)
                    mode = "non_promotable_silver_preview" if flags else "gold_only"
                    self.assertIn(f"`{mode}`", write.call_args.args[0])

    def test_loaders_reject_legacy_and_group_decisions(self) -> None:
        from tools.learning.gold_dataset import load_approved_gold_for_eval, load_approved_gold_for_training

        with Scratch() as tmp:
            root = Path(tmp)
            for key, scope in (("legacy", None), ("batch", "batch")):
                snapshots.save_snapshot(root, dict(_approved(key, scope), cohort="train"))
            admitted, stats = load_approved_gold_for_eval(root)
            self.assertEqual(admitted, [])
            self.assertFalse(stats["eligible_for_formal_eval"])
            self.assertEqual(stats["silver"], 2)
            with self.assertRaisesRegex(ValueError, "unapproved_snapshots_forbidden"):
                load_approved_gold_for_training(root, validation_snapshots_dir=None)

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
            self.assertEqual(snapshots.load_snapshot(path)["status"], "silver")
            before = path.read_bytes()
            self.assertEqual(synthesize.main(["verify", "--out", tmp, "--recheck-per-scope", "1"]), 0)
            self.assertEqual(before, path.read_bytes())
            self.assertEqual(snapshots.verify_sha256sums(root, recursive=True), 1)
            report = json.loads(output.getvalue().splitlines()[-1])
            self.assertEqual(report["counts"]["batch"], 1)
            self.assertEqual(report["recheck"]["batch"], ["fixture"])

    def test_cli_signoff_checks_snapshot_and_original_identity(self) -> None:
        meta = {"code": "fixture", "group": "test", "family": "fixture", "sha": "a" * 64}
        with (
            Scratch() as tmp,
            patch.object(synthesize, "scan", return_value=({}, None)),
            patch.object(synthesize, "documents", return_value=[meta]),
            redirect_stdout(io.StringIO()),
        ):
            root = Path(tmp)
            path = snapshots.save_snapshot(root, _silver("fixture"), compressed=True, subdir="test")
            args = ["approve", "fixture", "--reviewer", "tester", "--review-scope", "individual", "--out", tmp]
            before = path.read_bytes()
            self.assertEqual(synthesize.main(args), 1)
            self.assertEqual(synthesize.main([*args, "--snapshot-sha", "0" * 64]), 1)
            checked = [*args, "--snapshot-sha", hashlib.sha256(before).hexdigest()]
            meta["sha"] = "b" * 64
            self.assertEqual(synthesize.main(checked), 1)
            self.assertEqual(path.read_bytes(), before)
            meta["sha"] = "a" * 64

            def locked_save(*args, **kwargs):
                fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(fd)
                return snapshots.save_snapshot(*args, **kwargs)

            with patch.object(synthesize, "save_snapshot", side_effect=locked_save):
                self.assertEqual(synthesize.main(checked), 0)
            self.assertEqual(snapshots.load_snapshot(path)["status"], "gold_verified")
            self.assertEqual(synthesize.main(checked), 1)
            self.assertEqual(snapshots.verify_sha256sums(root, recursive=True), 1)

    def test_rebuild_refuses_to_overwrite_a_concurrent_review(self) -> None:
        meta = {"code": "fixture", "group": "test", "family": "fixture", "sha": "a" * 64, "format": "txt"}
        with (
            Scratch() as tmp,
            patch.object(synthesize, "prepare", return_value=Path(tmp)),
            patch.object(synthesize, "_load_docs", return_value=[meta]),
            redirect_stdout(io.StringIO()),
        ):
            root = Path(tmp)
            path = snapshots.save_snapshot(root, _silver("fixture"), compressed=True, subdir="test")

            def build(*unused):
                snapshots.save_snapshot(root, _approved("fixture", "individual"), compressed=True, subdir="test")
                return meta, _silver("fixture")

            with patch.object(synthesize, "_build_one", side_effect=build):
                self.assertEqual(synthesize.main(["build", "--out", tmp, "--force-overwrite-gold"]), 1)
            self.assertEqual(snapshots.load_snapshot(path)["status"], "gold_verified")
            self.assertEqual(snapshots.verify_sha256sums(root, recursive=True), 1)
