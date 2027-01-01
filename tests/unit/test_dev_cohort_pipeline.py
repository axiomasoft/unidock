"""Unit tests for synthetic crop generation, isolated dev cohort init, and D15 bundle export."""

from __future__ import annotations

import unittest
from pathlib import Path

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
            save_snapshot(
                val_dir,
                _snap("VAL-1", "fam_reserved", cohort="validation"),
                compressed=True,
                subdir="common",
                update_manifest=True,
            )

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
                        review_scope="individual",
                    )
                    save_snapshot(train_snaps, s, compressed=True, subdir="dev", update_manifest=False)
            from tools.eval.snapshots import write_sha256sums

            write_sha256sums(train_snaps, recursive=True)

            # With only 10 synthetic crops -> critic_v2 blocked on synthetic minimum.
            rep_blocked = evaluate_gold_training_readiness(
                val_dir, train_snapshots_dir=train_snaps, synthetic_dir=syn_dir
            )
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

            with patch(
                "tools.learning.dev_cohort.verify_synthetic_dir",
                return_value=(5000, {"available": True, "count": 5000}),
            ):
                exp = export_dev_bundle(train_snaps, syn_dir, bundle_dir, validation_snapshots_dir=val_dir)
            self.assertEqual(exp["real_records"], 150)
            auth, _j, _resolve, meta = load_amendment_bundle(bundle_dir)
            self.assertEqual(len(auth.records), 150)
            self.assertEqual({row["review_scope"] for row in auth.records.values()}, {"individual"})
            self.assertEqual(meta["cohorts"], ["development"])

            # Verify export_dev_bundle extracts real crops from unpacked_dir images when provided.
            from PIL import Image

            unpacked = root / "unpacked"
            unpacked.mkdir(parents=True, exist_ok=True)
            for fi in range(30):
                img_path = unpacked / f"sample_{fi:02d}.jpg"
                Image.new("RGB", (200, 120), (18, 80 + fi * 3, 250 - fi * 3)).save(img_path, format="JPEG")
                for di in range(5):
                    s = approve_snapshot(
                        _snap(f"DEV-{fi:02d}-{di}", f"dev_fam_{fi:03d}", cohort="train", text=f"{fi},{di:02d}"),
                        reviewer="human_reviewer",
                        review_scope="individual",
                    )
                    s["provenance"]["source_file"] = img_path.name
                    s["pages"][0]["blocks"][0]["bbox"] = [di * 10000, 0, di * 10000 + 300000, 420000]
                    save_snapshot(train_snaps, s, compressed=True, subdir="dev", update_manifest=False)
            write_sha256sums(train_snaps, recursive=True)
            bundle_real = root / "bundle_real"
            with patch(
                "tools.learning.dev_cohort.verify_synthetic_dir",
                return_value=(5000, {"available": True, "count": 5000}),
            ):
                exp_real = export_dev_bundle(
                    train_snaps, syn_dir, bundle_real, validation_snapshots_dir=val_dir, unpacked_dir=unpacked
                )
            self.assertEqual(exp_real["real_records"], 150)
            crop_png = next((bundle_real / "crops").glob("*.png"))
            with Image.open(crop_png) as cim:
                r, g, b = cim.convert("RGB").getpixel((10, 10))
                self.assertGreater(b, 150)
                self.assertLess(r, 60)

    def test_dev_cohort_intake_validator_and_cli_exit_codes(self) -> None:
        from tools.learning import __main__ as cli_main
        from tools.learning.dev_cohort_intake import inspect_dev_cohort, register_dev_document

        with Scratch() as tmp:
            root = Path(tmp)
            val_dir = root / "val"
            save_snapshot(
                val_dir,
                _snap("VAL-1", "fam_reserved", cohort="validation"),
                compressed=True,
                subdir="common",
                update_manifest=True,
            )
            cohort_dir = root / "dev"
            init_dev_cohort(cohort_dir, validation_snapshots_dir=val_dir)

            sample_pdf = cohort_dir / "unpacked" / "new_doc.pdf"
            sample_pdf.write_bytes(b"%PDF-1.7\nhello-new-doc\n")
            rec = register_dev_document(
                cohort_dir,
                sample_pdf,
                family_id="dev_fam_new_01",
                category="superscripts_and_symbols",
                validation_snapshots_dir=val_dir,
            )
            self.assertEqual(rec["cohort"], "development")

            # Family overlap against validation archive MUST fail closed.
            with self.assertRaisesRegex(ValueError, "validation_family_overlap"):
                register_dev_document(
                    cohort_dir,
                    sample_pdf,
                    family_id="fam_reserved",
                    category="skew_1_5deg",
                    validation_snapshots_dir=val_dir,
                )

            # SHA overlap against validation archive MUST fail closed.
            import hashlib

            val_sha = hashlib.sha256(sample_pdf.read_bytes()).hexdigest()
            s_dup = _snap("VAL-2", "fam_other", cohort="validation")
            s_dup["source_sha"] = val_sha
            save_snapshot(val_dir, s_dup, compressed=True, subdir="common", update_manifest=True)
            with self.assertRaisesRegex(ValueError, "validation_sha_overlap"):
                register_dev_document(
                    cohort_dir,
                    sample_pdf,
                    family_id="dev_fam_new_02",
                    category="skew_1_5deg",
                    validation_snapshots_dir=val_dir,
                )

            # CLI returns 2 on SHA overlap and 0 on clean cohort.
            md_out = root / "tax.md"
            rc_bad = cli_main.main(
                [
                    "intake-dev-cohort",
                    "--dev-cohort",
                    str(cohort_dir),
                    "--validation-snapshots",
                    str(val_dir),
                    "--md-out",
                    str(md_out),
                ]
            )
            self.assertEqual(rc_bad, 2)
            self.assertTrue(md_out.is_file())

            # Clean cohort returns 0.
            clean_cohort = root / "dev_clean"
            init_dev_cohort(clean_cohort, validation_snapshots_dir=val_dir)
            rep_clean = inspect_dev_cohort(clean_cohort, validation_snapshots_dir=val_dir, synthetic_dir=None)
            self.assertTrue(rep_clean["cohort_isolation_ok"])
            self.assertEqual(rep_clean["unique_dev_families"], 0)
            rc_ok = cli_main.main(
                [
                    "intake-dev-cohort",
                    "--dev-cohort",
                    str(clean_cohort),
                    "--validation-snapshots",
                    str(val_dir),
                ]
            )
            self.assertEqual(rc_ok, 0)


if __name__ == "__main__":
    unittest.main()
