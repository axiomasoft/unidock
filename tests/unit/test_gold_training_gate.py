"""Unit tests for gold_verified training/eval gates, matrix gate, and PDF block assembly."""

from __future__ import annotations

import unittest
from decimal import Decimal
from pathlib import Path

from benchmarks.corpus.snapshot_visual_blocks import (
    assemble_pdf_page_blocks,
    classify_cell_decimal,
)
from benchmarks.ocr.matrix import inspect_gold_gate
from ops.scratch import Scratch
from tools.eval.snapshots import (
    ModelVisaPolicy,
    approve_snapshot,
    save_snapshot,
    stamp_model_visa,
)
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
            save_snapshot(
                train_dir,
                _snap("TR-1", "fam_tr", cohort="train"),
                compressed=True,
                subdir="common",
                update_manifest=True,
            )
            with self.assertRaisesRegex(ValueError, "unapproved_snapshots_forbidden_in_training"):
                load_approved_gold_for_training(train_dir, validation_snapshots_dir=val_dir)

            # Approved train snapshot with overlapping validation family rejected (D15).
            bad_train = approve_snapshot(
                _snap("TR-1", "fam_val", cohort="train"), review_scope="individual", reviewer="alice"
            )
            save_snapshot(train_dir, bad_train, compressed=True, subdir="common", update_manifest=True)
            with self.assertRaisesRegex(ValueError, "validation_family_leak_in_training"):
                load_approved_gold_for_training(train_dir, validation_snapshots_dir=val_dir)

            # Approved train snapshot with non-train cohort rejected.
            bad_cohort = approve_snapshot(
                _snap("TR-1", "fam_tr", cohort="validation"), review_scope="individual", reviewer="alice"
            )
            save_snapshot(train_dir, bad_cohort, compressed=True, subdir="common", update_manifest=True)
            with self.assertRaisesRegex(ValueError, "non_train_cohort_forbidden_in_training"):
                load_approved_gold_for_training(train_dir, validation_snapshots_dir=val_dir)

            # Properly approved train snapshot passes!
            good_train = approve_snapshot(
                _snap("TR-1", "fam_tr", cohort="train"), review_scope="individual", reviewer="alice"
            )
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
            {
                "kind": "word",
                "profile": "ocr",
                "text": "100,00",
                "pdf_mpt": [[10, 20], [50, 20], [50, 30], [10, 30]],
            },  # row 4
            {
                "kind": "word",
                "profile": "ocr",
                "text": "Heading",
                "pdf_mpt": [[10, 5], [90, 5], [90, 15], [10, 15]],
            },  # row 5
            {
                "kind": "word",
                "profile": "ocr",
                "text": "Line2",
                "pdf_mpt": [[10, 100], [90, 100], [90, 110], [10, 110]],
            },  # row 6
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

    def test_verification_visa_human_vs_model_and_eval_barrier(self) -> None:
        with Scratch() as tmp:
            root = Path(tmp)
            val_dir = root / "val"
            train_dir = root / "train"
            save_snapshot(val_dir, _snap("VAL-1", "fam_val"), compressed=True, subdir="common", update_manifest=True)

            # Reject confidence < 1.0 or discrepancies under default strict ModelVisaPolicy.
            with self.assertRaisesRegex(ValueError, "model_visa_confidence_too_low"):
                stamp_model_visa(
                    _snap("TR-LOW", "fam_tr", cohort="train"), model_id="gemini-neon-high", confidence=Decimal("0.95")
                )
            with_disc = _snap("TR-DISC", "fam_tr", cohort="train")
            with_disc["provenance"]["discrepancies"] = [{"kind": "ocr_mismatch"}]
            with self.assertRaisesRegex(ValueError, "model_visa_discrepancies_exceeded"):
                stamp_model_visa(with_disc, model_id="gemini-neon-high", confidence=Decimal("1.0"))

            # Valid model visa MUST keep status='silver' and human_verified=False.
            m_snap = stamp_model_visa(
                _snap("TR-MODEL", "fam_m", cohort="train"),
                model_id="gemini-neon-high",
                confidence=Decimal("1.0000"),
                part_scope="page:1",
                notes="clean visual check",
            )
            self.assertEqual(m_snap["status"], "silver")
            self.assertFalse(m_snap["provenance"]["human_verified"])
            self.assertEqual(m_snap["provenance"]["verification_visa"]["verifier_kind"], "model")
            self.assertEqual(m_snap["provenance"]["part_visas"]["page:1"]["verifier_id"], "gemini-neon-high")

            # Formal eval ALWAYS rejects model-verified silver.
            save_snapshot(
                val_dir,
                stamp_model_visa(_snap("VAL-M", "fam_val_m"), model_id="gemini-neon-high"),
                compressed=True,
                subdir="common",
                update_manifest=True,
            )
            eval_gold, eval_stats = load_approved_gold_for_eval(val_dir)
            self.assertEqual(eval_gold, [])
            self.assertFalse(eval_stats["eligible_for_formal_eval"])

            # Training default (allow_model_verified_silver=False) rejects model-verified silver.
            save_snapshot(train_dir, m_snap, compressed=True, subdir="common", update_manifest=True)
            with self.assertRaisesRegex(ValueError, "unapproved_snapshots_forbidden_in_training"):
                load_approved_gold_for_training(train_dir, validation_snapshots_dir=val_dir)

            # Opt-in T20 dev training accepts valid model visa + human visa together.
            h_snap = approve_snapshot(
                _snap("TR-HUMAN", "fam_h", cohort="train"), review_scope="individual", reviewer="vostrikov"
            )
            self.assertEqual(h_snap["provenance"]["verification_visa"]["verifier_kind"], "human")
            save_snapshot(train_dir, h_snap, compressed=True, subdir="common", update_manifest=True)

            loaded = load_approved_gold_for_training(
                train_dir,
                validation_snapshots_dir=val_dir,
                allow_model_verified_silver=True,
                model_visa_policy=ModelVisaPolicy(allowed_models=frozenset({"gemini-neon-high"})),
            )
            self.assertEqual(sorted(s["snapshot_id"] for s in loaded), ["TR-HUMAN", "TR-MODEL"])

            rep_default = evaluate_gold_training_readiness(val_dir, train_snapshots_dir=train_dir, synthetic_count=0)
            self.assertEqual(rep_default["training_visa_breakdown"], {"human": 1, "model": 1})
            self.assertEqual(rep_default["training_unique_families"], 1)
            rep_opt = evaluate_gold_training_readiness(
                val_dir,
                train_snapshots_dir=train_dir,
                synthetic_count=0,
                allow_model_verified_silver=True,
            )
            self.assertEqual(rep_opt["training_unique_families"], 2)

            # Un-visa'd raw silver still fails closed even with allow_model_verified_silver=True.
            save_snapshot(
                train_dir,
                _snap("TR-RAW", "fam_r", cohort="train"),
                compressed=True,
                subdir="common",
                update_manifest=True,
            )
            with self.assertRaisesRegex(ValueError, "unapproved_snapshots_forbidden_in_training"):
                load_approved_gold_for_training(
                    train_dir, validation_snapshots_dir=val_dir, allow_model_verified_silver=True
                )

    def test_bundle_relative_path_and_processor_mapping(self) -> None:
        import os

        from tools.learning.amendments import load_amendment_bundle
        from tools.learning.dev_cohort import _build_bundle_entries
        from tools.learning.isolate import PROCESSOR

        with Scratch() as tmp:
            root = Path(tmp)
            orig_dir, crop_dir = root / "originals", root / "crops"
            orig_dir.mkdir()
            crop_dir.mkdir()
            s1 = approve_snapshot(_snap("S1", "fam1", cohort="train"), review_scope="individual", reviewer="alice")
            s1["pages"][0]["blocks"] = [
                {
                    "block_id": "b1",
                    "role": "paragraph",
                    "bbox": [0, 0, 10, 10],
                    "text": "123",
                    "visibility": "visible",
                    "criticality": "normal",
                }
            ]
            s2 = approve_snapshot(_snap("S2", "fam2", cohort="train"), review_scope="individual", reviewer="alice")
            s2["pages"][0]["blocks"] = [
                {
                    "block_id": "b1",
                    "role": "paragraph",
                    "bbox": [0, 0, 10, 10],
                    "text": "123",
                    "visibility": "visible",
                    "criticality": "normal",
                }
            ]
            origins, records, perms, _val_items, visa, skipped = _build_bundle_entries(
                [s1, s2],
                originals_dir=orig_dir,
                crops_dir=crop_dir,
                unpacked_dir=None,
                purpose="general",
                eff_processor=PROCESSOR["critic_v2"],
                exp=9e12,
            )
            self.assertEqual(skipped, 1)
            self.assertEqual(len(records), 1)
            self.assertEqual(visa, {"human": 1, "model": 0})
            only_perm = next(iter(perms.values()))
            self.assertEqual(only_perm["scope"][2], "multitask-critic-v2")
            (root / "bundle.json").write_text(
                __import__("json").dumps(
                    {
                        "v": 1,
                        "origins": origins,
                        "records": records,
                        "permissions": perms,
                        "originals_dir": "originals",
                        "crops_dir": "crops",
                    }
                ),
                encoding="utf-8",
            )
            rel = os.path.relpath(root, Path.cwd())
            auth, _j, resolve_crop, _meta = load_amendment_bundle(rel)
            auth.check("S1", "general", PROCESSOR["critic_v2"], set(), set())
            self.assertTrue(resolve_crop(records["S1"]["target"]))

    def test_critic_eval_fails_closed_without_error_label_and_train_unwraps_dict_label(self) -> None:
        import hashlib
        import json

        from PIL import Image

        from tools.learning.evaluate import evaluate_predictions
        from tools.learning.train import _extract_label_text, train_critic_v2_contour_a

        # evaluate_predictions MUST fail closed when both is_error and y1 are absent (no comma heuristic!).
        with self.assertRaisesRegex(ValueError, "missing_critic_error_label"):
            evaluate_predictions(
                "critic_v2",
                [{"crop_sha": "s1", "family": "f1", "label": "12,34", "address": {"part": "p1", "ref": "r1"}}],
                {"s1": [{"p_err": 0.1, "score": 0.9}, 1.0, None]},
            )
        self.assertEqual(_extract_label_text({"text": "1 этап"}), "1 этап")
        self.assertEqual(_extract_label_text("plain"), "plain")

        # train_critic_v2_contour_a must unwrap dict labels and record balanced class counts.
        with Scratch() as tmp:
            ds = Path(tmp) / "ds"
            out = Path(tmp) / "out"
            ds.mkdir()
            rows = []
            for i in range(6):
                color = (240, 240, 240) if i % 2 == 0 else (40, 40, 40)
                fname = f"c{i}.png"
                Image.new("RGB", (64, 24), color).save(ds / fname, format="PNG")
                sha_hex = hashlib.sha256((ds / fname).read_bytes()).hexdigest()
                is_err = bool(i % 2)
                rows.append(
                    {
                        "issue": f"i{i}",
                        "family": f"f{i}",
                        "cohort": "development",
                        "split": "train",
                        "file": fname,
                        "target": {"original": sha_hex, "crop_sha": sha_hex},
                        "label": {"text": "100,00"},
                        "y1": "bad" if is_err else "100,00",
                        "y2": "100,00",
                        "is_error": is_err,
                    }
                )
            (ds / "manifest.json").write_text(
                json.dumps(
                    {
                        "v": 1,
                        "purpose": "general",
                        "processor": "multitask-critic-v2",
                        "cohorts": ["development"],
                        "rows": rows,
                    }
                ),
                encoding="utf-8",
            )
            metrics = train_critic_v2_contour_a(ds, out, epochs=8, lr=0.1, base_model_dir=Path(tmp) / "nobase")
            self.assertEqual(metrics["positive_count"], 3)
            self.assertEqual(metrics["negative_count"], 3)
            self.assertFalse(metrics["base_loaded_from_disk"])


if __name__ == "__main__":
    unittest.main()
