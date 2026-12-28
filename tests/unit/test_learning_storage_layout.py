"""Unit tests for the dedicated `learning/` workspace layout, schemas, and per-family backups."""

from __future__ import annotations

import hashlib
import json
import os
import unittest
from pathlib import Path
from unittest import mock

import jsonschema

from ops.scratch import Scratch
from tools.learning import __main__ as learning_cli
from tools.learning.backup import (
    BackupPolicy,
    RestorePolicy,
    create_learning_backup,
    default_backup_out_path,
    inspect_learning_backup,
    restore_learning_backup,
)
from tools.learning.layout import (
    ENV_LEARNING_ROOT,
    LearningPaths,
    check_learning_layout,
    init_learning_layout,
    resolve_learning_root,
    validate_dataset_envelope,
)

ROOT = Path(__file__).resolve().parents[2]
SNAP_SUMS = ROOT / "corpus/snapshots/SHA256SUMS"
LEARNING_SCHEMAS = (
    "schemas/learning/v1/storage-layout.json",
    "schemas/learning/v1/dataset-envelope.json",
    "schemas/learning/v1/backup-manifest.json",
    "schemas/learning/v1/datasets/critic-v2.json",
    "schemas/learning/v1/datasets/tsr-edges.json",
    "schemas/learning/v1/datasets/calibration.json",
    "schemas/learning/v1/datasets/l1-lora.json",
)


def _sample_envelope(family_id: str, schema_rel: str, payload: dict[str, object]) -> dict[str, object]:
    return {
        "schema": "learning-dataset-envelope/1",
        "model_family": family_id,
        "family_storage_schema": schema_rel,
        "dataset_id": f"{family_id}-ds-001",
        "created_at": "2026-12-28T10:00:00+00:00",
        "seed": 20261224,
        "cohorts": ["development", "synthetic"],
        "cohort_isolation_verified": True,
        "storage": {
            "format": "tar.gz",
            "compression": "gzip",
            "deduplicated": True,
            "regenerable_from_cohorts": True,
            "record_count": 1,
            "total_bytes": 128,
        },
        "provenance": {
            "source_cohort": "development",
            "journal_path": "learning/datasets/critic_v2/dev-bundle/journal.jsonl",
            "sha256": "a" * 64,
        },
        "payload": payload,
    }


class LearningStorageLayoutTests(unittest.TestCase):
    def test_all_learning_schemas_are_valid_draft_2020_12(self) -> None:
        for rel in LEARNING_SCHEMAS:
            schema_path = ROOT / rel
            self.assertTrue(schema_path.is_file(), rel)
            doc = json.loads(schema_path.read_text(encoding="utf-8"))
            jsonschema.Draft202012Validator.check_schema(doc)

    def test_init_check_layout_and_env_override(self) -> None:
        with Scratch() as tmp:
            custom = Path(tmp) / "custom-learning"
            with mock.patch.dict(os.environ, {ENV_LEARNING_ROOT: str(custom)}):
                self.assertEqual(resolve_learning_root(), custom)
                init_rep = init_learning_layout()
                self.assertTrue(init_rep["ok"])
                self.assertTrue((custom / "layout.json").is_file())
                for fam in ("critic_v2", "tsr_edges", "calibration", "l1_lora"):
                    self.assertTrue((custom / "models" / fam / "backups").is_dir())
                    self.assertTrue((custom / "datasets" / fam).is_dir())
                chk = check_learning_layout()
                self.assertTrue(chk["ok"], chk["errors"])
                self.assertEqual(set(chk["families"].keys()), {"critic_v2", "tsr_edges", "calibration", "l1_lora"})

            # CLI round-trip on isolated path.
            self.assertEqual(learning_cli.main(["init-layout", "--root", str(custom)]), 0)
            self.assertEqual(learning_cli.main(["check-layout", "--root", str(custom)]), 0)

    def test_validate_dataset_envelope_for_all_families_and_rejects_validation_cohort(self) -> None:
        samples = [
            (
                "critic_v2",
                "schemas/learning/v1/datasets/critic-v2.json",
                {
                    "schema": "learning-dataset-critic-v2/1",
                    "crop_store": {
                        "mode": "tar.gz",
                        "path": "crops.tar.gz",
                        "deduplicated_by_sha256": True,
                        "rgb_format": "RGB8",
                    },
                    "rows": [
                        {
                            "id": "r1",
                            "family_id": "fam_dev_1",
                            "cohort": "development",
                            "split": "train",
                            "crop_sha256": "b" * 64,
                            "crop_ref": "crops/b.png",
                            "y1": "100",
                            "y2": "100",
                            "is_error": False,
                            "defects": [],
                            "meta_features": [0.0, 1.0],
                            "ctc_stats": None,
                        }
                    ],
                },
            ),
            (
                "tsr_edges",
                "schemas/learning/v1/datasets/tsr-edges.json",
                {
                    "schema": "learning-dataset-tsr-edges/1",
                    "records_file": "edges.jsonl.gz",
                    "feature_dim": 14,
                    "requires_image_crops": False,
                    "row_schema": {
                        "family_id": "string",
                        "cohort": "development",
                        "split": "train",
                        "features_14": "number[14]",
                        "label": "integer",
                        "weight": "number",
                    },
                },
            ),
            (
                "calibration",
                "schemas/learning/v1/datasets/calibration.json",
                {
                    "schema": "learning-dataset-calibration/1",
                    "records_file": "observations.jsonl.gz",
                    "requires_image_crops": False,
                    "strata_keys": ["modality", "criticality"],
                    "row_schema": {
                        "family_id": "string",
                        "cohort": "development",
                        "split": "train",
                        "modality": "string",
                        "criticality": "string",
                        "raw_score": "number",
                        "correct": "boolean",
                    },
                },
            ),
            (
                "l1_lora",
                "schemas/learning/v1/datasets/l1-lora.json",
                {
                    "schema": "learning-dataset-l1-lora/1",
                    "base_v0_sha256": "c" * 64,
                    "allow_lora_on_lora": False,
                    "shard_format": "tar.gz",
                    "shards": [{"path": "shard-000.tar.gz", "sha256": "d" * 64, "count": 1, "bytes": 1024}],
                    "rows": [
                        {
                            "id": "l1",
                            "family_id": "fam_dev_2",
                            "cohort": "development",
                            "split": "train",
                            "crop_sha256": "e" * 64,
                            "crop_ref": "shard-000.tar.gz::l1.png",
                            "gold_text": "123,45",
                            "script": "cyrillic",
                        }
                    ],
                },
            ),
        ]
        for fam, schema_rel, payload in samples:
            env = _sample_envelope(fam, schema_rel, payload)
            validated = validate_dataset_envelope(env, family_id=fam)
            self.assertEqual(validated["model_family"], fam)

            bad_cohort = {**env, "cohorts": ["validation"]}
            with self.assertRaisesRegex(ValueError, "dataset_envelope_invalid"):
                validate_dataset_envelope(bad_cohort, family_id=fam)

        bad_payload = _sample_envelope(
            "tsr_edges",
            "schemas/learning/v1/datasets/tsr-edges.json",
            {"schema": "learning-dataset-tsr-edges/1", "records_file": "edges.jsonl.gz", "feature_dim": 10},
        )
        with self.assertRaisesRegex(ValueError, "dataset_payload_invalid"):
            validate_dataset_envelope(bad_payload, family_id="tsr_edges")

    def test_global_and_per_family_backups_skip_cache_and_backups_recursion(self) -> None:
        sums_before = hashlib.sha256(SNAP_SUMS.read_bytes()).hexdigest()
        with Scratch() as tmp:
            root = Path(tmp) / "learning"
            init_learning_layout(root)
            paths = LearningPaths.from_root(root)
            (paths.model_dir("critic_v2") / "weights.bin").write_bytes(b"CRITIC-V2")
            (paths.model_dir("tsr_edges") / "tsr_edge_model.json").write_text('{"w":1}', encoding="utf-8")
            (paths.model_backups_dir("critic_v2") / "old.tar.gz").write_bytes(b"OLD-BACKUP")
            (paths.backups_dir / "existing.tar.gz").write_bytes(b"ROOT-BACKUP")
            (paths.dataset_dir("critic_v2") / "dataset.json").write_text('{"v":1}', encoding="utf-8")
            (paths.dataset_dir("tsr_edges") / "edges.jsonl.gz").write_bytes(b"EDGE")
            (paths.synthetic_dir / "manifest.json").write_text('{"count":1}', encoding="utf-8")
            (paths.dev_cohort_dir / "intake-manifest.json").write_text(
                json.dumps({"documents": [{"family_id": "fam_dev_x"}]}),
                encoding="utf-8",
            )
            (paths.workspace_dir / "state.json").write_text(json.dumps({"catalog_epoch": 2}), encoding="utf-8")

            # Global full-learning backup skips cache/ and backups/ by default.
            global_out = default_backup_out_path(root, profile="full-learning")
            self.assertEqual(global_out.parent, paths.backups_dir)
            create_learning_backup(global_out, profile="full-learning", learning_root=root)
            g_insp = inspect_learning_backup(global_out)
            g_files = {f["path"] for f in g_insp["manifest"]["files"]}
            self.assertEqual(g_insp["manifest"]["scope"], "all")
            self.assertIsNone(g_insp["manifest"]["model_family"])
            self.assertIn("models/critic_v2/weights.bin", g_files)
            self.assertIn("datasets/tsr_edges/edges.jsonl.gz", g_files)
            self.assertFalse(any(p.startswith("cache/") for p in g_files))
            self.assertFalse(any("backups/" in p for p in g_files))

            # Per-family backup goes to models/<family>/backups/ and includes only that family.
            fam_policy = BackupPolicy(profile="full-learning", model_family="critic_v2")
            fam_out = default_backup_out_path(root, profile="full-learning", model_family="critic_v2")
            self.assertEqual(fam_out.parent, paths.model_backups_dir("critic_v2"))
            create_learning_backup(fam_out, learning_root=root, policy=fam_policy)
            f_insp = inspect_learning_backup(fam_out)
            f_files = {f["path"] for f in f_insp["manifest"]["files"]}
            self.assertEqual(f_insp["manifest"]["scope"], "model-family")
            self.assertEqual(f_insp["manifest"]["model_family"], "critic_v2")
            self.assertIn("models/critic_v2/weights.bin", f_files)
            self.assertIn("datasets/critic_v2/dataset.json", f_files)
            self.assertFalse(any("tsr_edges" in p for p in f_files))
            self.assertFalse(any("backups/" in p for p in f_files))

            # Restore per-family backup into a clean target root.
            dst = Path(tmp) / "restored"
            rest = restore_learning_backup(
                fam_out,
                target_root=dst,
                validation_snapshots_dir=None,
                policy=RestorePolicy(dry_run=False),
            )
            self.assertTrue(rest["ok"])
            self.assertEqual((dst / "models/critic_v2/weights.bin").read_bytes(), b"CRITIC-V2")
            self.assertEqual((dst / "datasets/critic_v2/dataset.json").read_text(encoding="utf-8"), '{"v":1}')

        self.assertEqual(hashlib.sha256(SNAP_SUMS.read_bytes()).hexdigest(), sums_before)


if __name__ == "__main__":
    unittest.main()
