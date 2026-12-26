"""Unit tests for gold_verified training/eval gates, matrix gate, and PDF block assembly."""

from __future__ import annotations

from pathlib import Path
import unittest

from benchmarks.corpus.snapshot_visual_blocks import (
    assemble_pdf_page_blocks,
    classify_cell_decimal,
)
from benchmarks.ocr.matrix import inspect_gold_gate
from ops.scratch import Scratch
from tools.eval.snapshots import approve_snapshot, save_snapshot
from tools.learning.gold_dataset import (
    evaluate_gold_training_readiness,
    load_approved_gold_for_eval,
    load_approved_gold_for_training,
)


def _snap(doc_id: str, family_id: str, *, cohort: str = "validation", status: str = "silver") -> dict:
    return {
        "schema": "reference-snapshot/1",
        "snapshot_id": doc_id,
        "source_sha": "c" * 64,
        "family_id": family_id,
        "cohort": cohort,
        "status": status,
        "provenance": {
            "generator": "local-ocr/1",
            "model": "tesseract-best",
            "reviewer": None,
            "human_verified": False,
            "discrepancies": [],
        },
        "pages": [{"page": 1, "width_mpt": 595000.0, "height_mpt": 842000.0, "rotation": 0, "blocks": []}],
    }


class GoldTrainingGateAndBlocksTests(unittest.TestCase):
    def test_gold_only_eval_and_training_isolation(self) -> None:
        with Scratch() as tmp:
            root = Path(tmp)
            val_dir = root / "val"
            train_dir = root / "train"
            save_snapshot(val_dir, _snap("VAL-1", "fam_val"), compressed=True, subdir="common", update_manifest=True)
            approved_val, stats = load_approved_gold_for_eval(val_dir)
            self.assertEqual(approved_val, [])
            self.assertFalse(stats["eligible_for_formal_eval"])

            # Matrix gate blocks formal eval when 0 gold approved.
            _, gate = inspect_gold_gate(val_dir)
            self.assertFalse(gate["eligible_for_formal_eval"])

            # Unapproved silver snapshot rejected for training.
            save_snapshot(train_dir, _snap("TR-1", "fam_tr", cohort="train"), compressed=True, subdir="common", update_manifest=True)
            with self.assertRaisesRegex(ValueError, "unapproved_snapshots_forbidden_in_training"):
                load_approved_gold_for_training(train_dir, validation_snapshots_dir=val_dir)

            # Approved train snapshot with overlapping validation family rejected (D15).
            bad_train = approve_snapshot(_snap("TR-1", "fam_val", cohort="train"), reviewer="alice")
            save_snapshot(train_dir, bad_train, compressed=True, subdir="common", update_manifest=True)
            with self.assertRaisesRegex(ValueError, "validation_family_leak_in_training"):
                load_approved_gold_for_training(train_dir, validation_snapshots_dir=val_dir)

            # Approved train snapshot with non-train cohort rejected.
            bad_cohort = approve_snapshot(_snap("TR-1", "fam_tr", cohort="validation"), reviewer="alice")
            save_snapshot(train_dir, bad_cohort, compressed=True, subdir="common", update_manifest=True)
            with self.assertRaisesRegex(ValueError, "non_train_cohort_forbidden_in_training"):
                load_approved_gold_for_training(train_dir, validation_snapshots_dir=val_dir)

            # Properly approved train snapshot passes!
            good_train = approve_snapshot(_snap("TR-1", "fam_tr", cohort="train"), reviewer="alice")
            save_snapshot(train_dir, good_train, compressed=True, subdir="common", update_manifest=True)
            loaded = load_approved_gold_for_training(train_dir, validation_snapshots_dir=val_dir)
            self.assertEqual([s["snapshot_id"] for s in loaded], ["TR-1"])

            rep = evaluate_gold_training_readiness(val_dir, train_snapshots_dir=train_dir, synthetic_count=0)
            self.assertEqual(rep["fixed_fallback_ocr"], "tesseract-best")
            self.assertEqual(rep["training_eligible_gold"], 1)
            self.assertTrue(all(not b["ready"] for b in rep["branches"]))

    def test_snapshot_visual_table_cells_decimal_states_and_dedup(self) -> None:
        self.assertEqual(classify_cell_decimal("0"), ("zero", True))
        self.assertEqual(classify_cell_decimal("0,00"), ("zero", True))
        self.assertEqual(classify_cell_decimal(""), ("empty", False))
        self.assertEqual(classify_cell_decimal("—"), ("absent", False))
        self.assertEqual(classify_cell_decimal("1 234,50"), ("present", True))
        self.assertEqual(classify_cell_decimal("Item A"), ("present", False))

        # Rows are 1-indexed as emitted by local.observe().
        rows = [
            {"kind": "region", "gaps": ["suspicious_text_layer"]},
            {"kind": "native", "layer": "visible", "number": 1, "text": "noisy fullpage"},
            {"kind": "native", "layer": "hidden", "number": 2, "text": "hidden layer"},
            {"kind": "word", "profile": "ocr", "text": "100,00", "pdf_mpt": [[10, 20], [50, 20], [50, 30], [10, 30]]},  # row 4
            {"kind": "word", "profile": "ocr", "text": "Heading", "pdf_mpt": [[10, 5], [90, 5], [90, 15], [10, 15]]},  # row 5
            {"kind": "word", "profile": "ocr", "text": "Line2", "pdf_mpt": [[10, 100], [90, 100], [90, 110], [10, 110]]},  # row 6
            {"kind": "table"},
            {
                "kind": "cell",
                "rows": [0, 2],
                "columns": [0, 1],
                "pdf_mpt": [[10, 20], [80, 20], [80, 50], [10, 50]],
                "readings": {"prepared": {"text": "100,00", "words": [4]}},
            },
            {
                "kind": "cell",
                "rows": [0, 1],
                "columns": [1, 2],
                "pdf_mpt": [[80, 20], [120, 20], [120, 35], [80, 35]],
                "readings": {"ocr": {"text": "0,00", "words": []}},
            },
            {"kind": "line", "profile": "ocr", "block": 1, "paragraph": 1, "words": [4]},  # dup of table -> dropped
            {"kind": "line", "profile": "ocr", "block": 2, "paragraph": 1, "words": [5]},  # header
            {"kind": "line", "profile": "ocr", "block": 3, "paragraph": 1, "words": [6]},  # paragraph
        ]
        blocks = assemble_pdf_page_blocks(rows, page_no=1, w_mpt=595000.0, h_mpt=842000.0)
        tbl = next(b for b in blocks if b["role"] == "table")
        self.assertEqual(tbl["table"]["rows"], 2)
        self.assertEqual(tbl["table"]["cols"], 2)
        self.assertEqual(tbl["bbox"], [10.0, 20.0, 120.0, 50.0])
        c0 = tbl["table"]["cells"][0]
        c1 = tbl["table"]["cells"][1]
        self.assertEqual(c0["rowspan"], 2)
        self.assertEqual(c0["text"], "100,00")
        self.assertTrue(c0["critical"])
        self.assertEqual(c1["value_state"], "zero")
        # Duplicate OCR line inside table & noisy visible native dropped; hidden preserved!
        texts = [b["text"] for b in blocks]
        self.assertNotIn("noisy fullpage", texts)
        self.assertIn("hidden layer", texts)
        self.assertEqual(sum(1 for t in texts if t == "100,00"), 0)
        self.assertTrue(any(b["role"] == "header" and b["text"] == "Heading" for b in blocks))


if __name__ == "__main__":
    unittest.main()
