"""Unit tests for synthetic crop generation, isolated dev cohort init, and D15 bundle export."""

from __future__ import annotations

from pathlib import Path
import unittest

from ops.scratch import Scratch
from tools.eval.snapshots import approve_snapshot, save_snapshot
from tools.learning.amendments import load_amendment_bundle
from tools.learning.dev_cohort import (
    export_dev_bundle,
    generate_synthetic_crops,
    init_dev_cohort,
    verify_synthetic_dir,
)
from tools.learning.gold_dataset import evaluate_gold_training_readiness


def _snap(doc_id: str, family_id: str, *, cohort: str = "train", text: str = "123,45") -> dict:
    return {
        "schema": "reference-snapshot/1",
        "snapshot_id": doc_id,
        "source_sha": "d" * 64,
        "family_id": family_id,
        "cohort": cohort,
        "status": "silver",
        "provenance": {
            "generator": "local-ocr/1",
            "model": "tesseract-best",
            "reviewer": None,
            "human_verified": False,
            "discrepancies": [],
        },
        "pages": [
            {
                "page": 1,
                "width_mpt": 595000.0,
                "height_mpt": 842000.0,
                "rotation": 0,
                "blocks": [
                    {
                        "block_id": "p1:b1",
                        "role": "paragraph",
                        "bbox": [1000.0, 1000.0, 50000.0, 20000.0],
                        "text": text,
                        "visibility": "visible",
                        "criticality": "critical",
                        "value_state": "present",
                    }
                ],
            }
        ],
    }


class DevCohortPipelineTests(unittest.TestCase):
    def test_synthetic_generation_and_verification(self) -> None:
        with Scratch() as tmp:
            syn_dir = Path(tmp) / "syn"
            info = generate_synthetic_crops(syn_dir, count=12, seed=42)
            self.assertEqual(info["count"], 12)
            cnt, report = verify_synthetic_dir(syn_dir)
            self.assertEqual(cnt, 12)
            self.assertTrue(report["available"])

    def test_init_dev_cohort_and_ready_bundle_export(self) -> None:
        with Scratch() as tmp:
            root = Path(tmp)
            val_dir = root / "val"
            save_snapshot(val_dir, _snap("VAL-1", "fam_reserved", cohort="validation"), compressed=True, subdir="common", update_manifest=True)

            cohort_dir = root / "dev"
            init_info = init_dev_cohort(cohort_dir, validation_snapshots_dir=val_dir)
            self.assertEqual(init_info["reserved_validation_families_count"], 1)

            syn_dir = root / "syn"
            generate_synthetic_crops(syn_dir, count=10, seed=7)

            # Create 30 disjoint train families x 5 human-approved gold_verified docs = 150 rows (n_eff = 30.0).
            train_snaps = Path(init_info["snapshots_dir"])
            for fi in range(30):
                for di in range(5):
                    s = approve_snapshot(
                        _snap(f"DEV-{fi:02d}-{di}", f"dev_fam_{fi:03d}", cohort="train", text=f"{fi},{di:02d}"),
                        reviewer="human_reviewer",
                    )
                    save_snapshot(train_snaps, s, compressed=True, subdir="dev", update_manifest=False)
            from tools.eval.snapshots import write_sha256sums

            write_sha256sums(train_snaps, recursive=True)

            # With only 10 synthetic crops -> critic_v2 blocked on synthetic minimum.
            rep_blocked = evaluate_gold_training_readiness(val_dir, train_snapshots_dir=train_snaps, synthetic_dir=syn_dir)
            self.assertEqual(rep_blocked["training_eligible_gold"], 150)
            self.assertAlmostEqual(rep_blocked["training_n_eff"], 30.0, places=2)
            c_blocked = next(b for b in rep_blocked["branches"] if b["branch"] == "critic_v2")
            self.assertFalse(c_blocked["ready"])

            # With synthetic_count=5000 -> critic_v2 ready == True!
            rep_ready = evaluate_gold_training_readiness(val_dir, train_snapshots_dir=train_snaps, synthetic_count=5000)
            c_ready = next(b for b in rep_ready["branches"] if b["branch"] == "critic_v2")
            self.assertTrue(c_ready["ready"], f"unexpected reasons: {c_ready['reasons']}")

            # Verify export_dev_bundle enforces synthetic_dir readiness & exports valid D15 bundle.
            bundle_dir = root / "bundle"
            with self.assertRaisesRegex(ValueError, "critic_v2_readiness_blocked"):
                export_dev_bundle(train_snaps, syn_dir, bundle_dir, validation_snapshots_dir=val_dir)

            # Patch verify_synthetic_dir only to simulate 5000 generated crops quickly in unit test.
            from unittest.mock import patch

            with patch("tools.learning.dev_cohort.verify_synthetic_dir", return_value=(5000, {"available": True, "count": 5000})):
                exp = export_dev_bundle(train_snaps, syn_dir, bundle_dir, validation_snapshots_dir=val_dir)
            self.assertEqual(exp["real_records"], 150)
            auth, _j, _resolve, meta = load_amendment_bundle(bundle_dir)
            self.assertEqual(len(auth.records), 150)
            self.assertEqual(meta["cohorts"], ["development"])


if __name__ == "__main__":
    unittest.main()
