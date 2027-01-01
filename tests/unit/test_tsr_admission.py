"""TSR admission must cover both collections actually consumed by the trainer."""

import hashlib
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from ops.scratch import Scratch
from tools.learning.tsr_edge_trainer import run_cli_from_dataset


def _edge(**overrides) -> dict:
    row = {"family_id": "s1", "cohort": "synthetic", "label": 1, "features": [1] * 14}
    return {**row, **overrides}


def _train(edges: list[dict], fusion: list[dict] | None = None, **options) -> dict:
    with Scratch() as tmp:
        base = Path(tmp)
        payload = {"edges": edges, "fusion": fusion}
        raw = json.dumps(payload).encode()
        manifest = {"samples_sha256": hashlib.sha256(raw).hexdigest(), "epochs": 1, **options}
        (base / "samples.json").write_bytes(raw)
        (base / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        return run_cli_from_dataset(base, base / "out")


class TsrAdmissionTests(TestCase):
    def test_fictitious_rows_are_never_used_for_admission(self) -> None:
        fake = {"family_id": "a", "cohort": "development", "human_verified": True}
        for options in ({}, {"samples_file": "samples.json"}):
            for rows in ([], [fake]):
                with self.subTest(options=options, rows=rows), self.assertRaisesRegex(ValueError, "tsr_manifest_rows"):
                    _train([_edge()], None, rows=rows, **options)

    def test_unverified_real_or_revoked_samples_fail_before_training(self) -> None:
        for record in (
            _edge(cohort="development", family_id="dev"),
            _edge(cohort="development", family_id="dev", human_verified=True),
            _edge(cohort="development", family_id="dev", status="revoked"),
            _edge(cohort="development", family_id="dev", status="gold_verified", review_scope="batch"),
        ):
            for edges, fusion in (([record], None), ([_edge()], [record])):
                with (
                    self.subTest(edges=edges, fusion=fusion),
                    patch(
                        "tools.learning.tsr_edge_trainer.train_edge_classifier", side_effect=AssertionError("trained")
                    ),
                    self.assertRaises(ValueError),
                ):
                    _train(edges, fusion)

    def test_split_overlap_across_input_collections_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "family_split_conflict"):
            _train([_edge(split="train")], [_edge(split="validation")])

    def test_model_evidence_in_fusion_restricts_admission(self) -> None:
        gold = _edge(
            cohort="development",
            status="gold_verified",
            family_id="a",
            review_scope="individual",
            human_verified=True,
            reviewer="test",
        )
        self.assertEqual(_train([gold])["admission"], "human-gold-reviewed")
        model = _edge(cohort="development", family_id="b", status="silver")
        self.assertEqual(_train([gold], [model])["admission"], "model-silver-shadow")

    def test_validation_examples_are_excluded_from_both_fit_steps(self) -> None:
        train = _edge()
        validation = _edge(family_id="s2", split="validation", label=0)
        expected = _train([train], [train])
        actual = _train([validation, train], [train, validation])
        self.assertEqual(actual["classifier"], expected["classifier"])
        self.assertEqual(actual["fusion"], expected["fusion"])
        self.assertEqual(actual["admission"], "synthetic-shadow")

    def test_extracted_reference_keeps_minimal_evidence_and_no_reviewer_name(self) -> None:
        from tools.learning.tsr_dataset import extract_tsr_edge_dataset_from_snapshots

        with Scratch() as tmp:
            root = Path(tmp)
            (root / "input.pdf").write_bytes(b"synthetic test input")
            snapshot = {
                "family_id": "unit",
                "source_sha": hashlib.sha256(b"synthetic test input").hexdigest(),
                "status": "gold_verified",
                "provenance": {"reviewer": "private-reviewer", "human_verified": True, "review_scope": "individual"},
                "pages": [{"page": 1, "blocks": [{"role": "table", "table": {"cells": [1]}}]}],
            }
            row = _edge(cohort="development", family_id="unit", split="train")
            with (
                patch("tools.learning.tsr_dataset.load_approved_gold_for_training", return_value=[snapshot]),
                patch("adapters.ocr.engines.worker.rasterize"),
                patch("tools.learning.tsr_dataset.extract_page_tsr_edges", return_value=[row]),
            ):
                result = extract_tsr_edge_dataset_from_snapshots(
                    root, root, root / "data", validation_snapshots_dir=root / "absent"
                )
            self.assertTrue(result["ok"])
            payload = (root / "data" / "samples.json").read_text(encoding="utf-8")
            self.assertNotIn("private-reviewer", payload)
            self.assertEqual(json.loads(payload)["edges"][0]["review_scope"], "individual")
            model = run_cli_from_dataset(root / "data", root / "out")
            self.assertEqual(model["admission"], "human-gold-reviewed")

    def test_hash_is_required_and_checked_before_fitting(self) -> None:
        for digest in (None, "", "0" * 64):
            with self.subTest(digest=digest), self.assertRaisesRegex(ValueError, "samples_sha256_mismatch"):
                _train([_edge()], samples_sha256=digest)

    def test_validation_cannot_promote_a_synthetic_fit(self) -> None:
        checked = _edge(
            cohort="development",
            family_id="dev",
            human_verified=True,
            status="gold_verified",
            reviewer="test",
            review_scope="individual",
            split="validation",
        )
        self.assertEqual(_train([_edge(), checked])["admission"], "synthetic-shadow")
        with self.assertRaisesRegex(ValueError, "disallowed_training_row_status"):
            _train([_edge(), dict(checked, status="revoked")])
