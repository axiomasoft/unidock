"""Unit tests for Track 5 ML training platform P0 fixes, plugins, gates, and runtime bridge."""

from __future__ import annotations

import hashlib
import json
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from adapters.ocr.engines.critic_v2 import MultiTaskCellCriticV2Model
from adapters.ocr.engines.model_loader import ModelBundleLoader, ModelLoadError, ModelLoadPolicy
from adapters.wire import sha
from ops.scratch import Scratch
from tools.eval.comparator_checks import parse_scale
from tools.eval.emit_passport import (
    build_passport_payload,
    generate_ed25519_keypair,
    sign_passport,
    verify_passport,
)
from tools.eval.snapshots import approve_snapshot, save_snapshot, write_sha256sums
from tools.learning import dev_cohort, infer, isolate, repro, train
from tools.learning.amendments import FileJournal
from tools.learning.cohort_guard import classify_dataset_admission
from tools.learning.registry import Registry, verify_manifest_attestation
from tools.learning.selection import Authority
from tools.learning.unlearning import ExactUnlearningExecutor, SisaPartitioner

ROOT = Path(__file__).resolve().parents[2]


def _make_dataset_fixture(
    root: Path,
    *,
    cohort: str = "development",
    verifier_kind: str | None = None,
    status: str | None = None,
    human_verified: bool | None = None,
) -> tuple[Authority, FileJournal, Path, str]:
    originals = root / "originals"
    orig_bytes = b"\x89PNG\r\n\x1a\npage-p0"
    orig_sha = sha(orig_bytes)
    (originals / orig_sha).mkdir(parents=True, exist_ok=True)
    (originals / orig_sha / "page.png").write_bytes(orig_bytes)

    crop_bytes = b"\x89PNG\r\n\x1a\ncrop-p0"
    crop_sha = sha(crop_bytes)
    basis_item = {"original": orig_sha, "crop_sha": crop_sha, "box": [0, 0, 192, 48]}
    rec: dict = {
        "purpose": "general",
        "family": "fam_p0",
        "split": "train",
        "state": "fixed",
        "author": "local-ocr/1",
        "reviewer": "human_alice",
        "target": basis_item,
        "basis": [basis_item],
        "label": "10,50",
    }
    if verifier_kind is not None:
        rec["verifier_kind"] = verifier_kind
    if status is not None:
        rec["status"] = status
        if status == "gold_verified":
            rec["review_scope"] = "individual"
    if human_verified is not None:
        rec["human_verified"] = human_verified
    rec["proof"] = sha([rec["reviewer"], rec["target"], rec["basis"], rec["label"]])

    issue = "iss_p0"
    processor = "multitask-critic-v2"
    gk = sha([issue, "general", processor])
    now = 1_700_000_000.0
    perms = {
        gk: {
            "grant_id": "grant-p0",
            "record": sha(rec),
            "scope": [issue, "general", processor],
            "issuer": "admin",
            "expires": now + 3600.0,
        }
    }
    origins = {
        orig_sha: {
            "cohort": cohort,
            "family": "fam_p0",
            "split": "train",
            "address": sha(basis_item),
        }
    }
    journal = FileJournal(root / "journal.jsonl")
    auth = Authority({issue: rec}, perms, origins, journal, originals, clock=lambda: now)
    ds_dir, _ = auth.export(root / "datasets", "general", processor, lambda _b: crop_bytes)
    return auth, journal, ds_dir, gk


def _critic_contract() -> dict:
    return {
        "operation": "critic_v2",
        "input": "RGB8",
        "schema": 1,
        "output": "critic_v2",
        "memory_mib": 128,
        "cpu_ms": 5,
        "usd8": 0,
        "gpu": False,
    }


def _snap(doc_id: str, family_id: str, *, cohort: str = "train", text: str = "12,34") -> dict:
    return {
        "schema": "reference-snapshot/1",
        "snapshot_id": doc_id,
        "source_sha": "a" * 64,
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


class MlPlatformP0FixesTests(unittest.TestCase):
    def test_parse_scale_handles_invalid_operation_without_name_error(self) -> None:
        self.assertEqual(parse_scale("not-a-decimal"), Decimal("1"))
        self.assertEqual(parse_scale("1000"), Decimal("1000"))
        self.assertEqual(parse_scale(None), Decimal("1"))

    def test_verify_passport_rejects_unpinned_tofu_by_default(self) -> None:
        priv, pub = generate_ed25519_keypair()
        payload = build_passport_payload({"schema": "d15-acceptance-verdict/1", "admitted": True, "stops": []})
        signed = sign_passport(payload, private_key_pem=priv)

        unpinned = verify_passport(signed)
        self.assertFalse(unpinned["ok"])
        self.assertEqual(unpinned["error"], "unpinned_public_key")

        self.assertTrue(verify_passport(signed, public_key_pem=pub)["ok"])
        self.assertTrue(verify_passport(signed, allow_self_signed=True)["ok"])

    def test_registry_persists_disabled_tombstones_across_restarts_and_blocks_loader(self) -> None:
        with Scratch() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            auth, _journal, ds_dir, gk = _make_dataset_fixture(
                ws, cohort="development", verifier_kind="human", status="gold_verified", human_verified=True
            )
            reg = Registry(ws / "models", auth, {ds_dir.name: ds_dir}, state_path=ws / "state.json")
            model = MultiTaskCellCriticV2Model()
            files = {
                "critic_v2.weights.bin": model.to_canonical_bytes(),
                "critic_v2.manifest.json": (json.dumps(model.metadata_dict(), sort_keys=True) + "\n").encode("utf-8"),
            }
            base_ver = reg.register(
                "multitask-critic", "critic_v2", files, _critic_contract(), "base-v0", "Apache-2.0", "base"
            )
            priv, pub = generate_ed25519_keypair()
            tuned_ver = reg.register(
                "multitask-critic",
                "critic_v2",
                files,
                _critic_contract(),
                "tuned-v1",
                "Apache-2.0",
                "dev",
                parents=(base_ver,),
                run={"dataset": ds_dir.name, "processor": "multitask-critic-v2", "purpose": "general"},
                hyperparams={"epochs": 10, "lr": 0.1},
                metrics_summary={"train_auroc": 0.99},
                trainer_spec_sha256="b" * 64,
                eval_report_sha256="c" * 64,
                signing_key_pem=priv,
            )
            meta, _ = reg.resolve(tuned_ver)
            self.assertEqual(meta["admission"], "human-gold-reviewed")
            self.assertIn("git_rev", meta["provenance"])
            self.assertIsNotNone(meta["provenance"]["requirements_sha256"])
            self.assertIsNotNone(meta["provenance"]["method_lock_sha256"])
            self.assertEqual(meta["provenance"]["trainer_spec_sha256"], "b" * 64)
            self.assertEqual(meta["provenance"]["eval_report_sha256"], "c" * 64)
            self.assertTrue(verify_manifest_attestation(meta, public_key_pem=pub)["ok"])
            _, wrong_pub = generate_ed25519_keypair()
            self.assertFalse(verify_manifest_attestation(meta, public_key_pem=wrong_pub)["ok"])

            # Write active catalog -> ModelBundleLoader loads human-gold-reviewed cleanly.
            catalog = {"critic_v2-base": base_ver, "critic_v2-tuned": tuned_ver}
            (ws / "state.json").write_text(
                json.dumps(
                    {
                        "v": 1,
                        "catalog_epoch": 1,
                        "datasets": {ds_dir.name: str(ds_dir)},
                        "catalog": {k: v.to_dict() for k, v in catalog.items()},
                    }
                ),
                encoding="utf-8",
            )
            loaded = ModelBundleLoader(ws).load_bundle(["critic_v2-tuned"])
            self.assertIsNotNone(loaded.critic_v2)

            # Disable persists to state.json; fresh Registry AND ModelBundleLoader reject fail-closed.
            disabled = reg.disable(gk, catalog)
            self.assertEqual(disabled, ["critic_v2-tuned"])
            restarted = Registry(ws / "models", auth, {ds_dir.name: ds_dir}, state_path=ws / "state.json")
            self.assertIn(tuned_ver, restarted.disabled)
            with self.assertRaisesRegex(ValueError, "disabled"):
                restarted.resolve(tuned_ver)
            with self.assertRaisesRegex(ModelLoadError, "version_revoked"):
                ModelBundleLoader(ws).load_bundle(["critic_v2-tuned"])

    def test_registry_distinguishes_model_silver_shadow_and_loader_rejects_by_default(self) -> None:
        with Scratch() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            auth, _journal, ds_dir, _gk = _make_dataset_fixture(
                ws, cohort="development", verifier_kind="model", status="silver", human_verified=False
            )
            reg = Registry(ws / "models", auth, {ds_dir.name: ds_dir}, state_path=ws / "state.json")
            model = MultiTaskCellCriticV2Model()
            files = {
                "critic_v2.weights.bin": model.to_canonical_bytes(),
                "critic_v2.manifest.json": (json.dumps(model.metadata_dict(), sort_keys=True) + "\n").encode("utf-8"),
            }
            ver = reg.register(
                "multitask-critic",
                "critic_v2",
                files,
                _critic_contract(),
                "silver-v1",
                "Apache-2.0",
                "model-silver",
                run={"dataset": ds_dir.name, "processor": "multitask-critic-v2", "purpose": "general"},
            )
            meta, _ = reg.resolve(ver)
            self.assertEqual(meta["admission"], "model-silver-shadow")
            (ws / "state.json").write_text(
                json.dumps({"v": 1, "catalog_epoch": 1, "datasets": {}, "catalog": {"critic_v2-tuned": ver.to_dict()}}),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ModelLoadError, "admission_rejected"):
                ModelBundleLoader(ws).load_bundle(["critic_v2-tuned"])
            allowed = ModelBundleLoader(
                ws,
                policy=ModelLoadPolicy(allowed_admissions=frozenset({"model-silver-shadow"})),
            ).load_bundle(["critic_v2-tuned"])
            self.assertIsNotNone(allowed.critic_v2)

    def test_multi_family_sisa_unlearning_returns_complete_slice_union(self) -> None:
        sisa = SisaPartitioner(num_shards=4, num_slices=4)
        rows = [{"family_id": f"fam_{i}", "id": i} for i in range(40)]
        sisa.add_rows(rows)
        # Pick 3 families that span distinct slices so union has >= 2 distinct slices.
        target_fams = ["fam_0", "fam_1", "fam_2", "fam_3", "fam_4"]
        expected_slices = sorted({sisa.locate_family(f)[1] for f in target_fams})

        class _MultiFamRegistry:
            def resolve_families(self, _key: str) -> tuple[str, ...]:
                return tuple(target_fams)

            def disable(self, _key: str, _cat: dict) -> list[str]:
                return []

        class _NoopJournal:
            def revoke(self, *_a, **_kw) -> None:
                pass

        ex = ExactUnlearningExecutor(
            registry=_MultiFamRegistry(),
            journal=_NoopJournal(),
            sisa_partitioner=sisa,
        )
        rep = ex.execute_revocation(
            grant_or_family="bulk-grant",
            catalog={},
            catalog_epoch=1,
            dataset_size=25_000,
        )
        assert rep.sisa_plan is not None
        self.assertEqual(rep.sisa_plan["affected_slices"], expected_slices)
        self.assertEqual(rep.sisa_plan["surviving_rows"], 35)
        self.assertEqual(sorted(rep.sisa_plan["revoked_families"]), sorted(target_fams))

    def test_train_cohort_guard_fails_closed_when_family_id_missing(self) -> None:
        with Scratch() as tmp:
            ds = Path(tmp) / "ds"
            ds.mkdir()
            img_path = ds / "c0.png"
            Image.new("RGB", (64, 24), (240, 240, 240)).save(img_path, format="PNG")
            digest = hashlib.sha256(img_path.read_bytes()).hexdigest()
            (ds / "manifest.json").write_text(
                json.dumps(
                    {
                        "v": 1,
                        "purpose": "general",
                        "processor": "multitask-critic-v2",
                        "cohorts": ["synthetic"],
                        "rows": [
                            {
                                "issue": "i0",
                                "file": "c0.png",
                                "split": "train",
                                "cohort": "synthetic",
                                "target": {"crop_sha": digest},
                                "label": "10",
                                "is_error": False,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "missing_family_id"):
                train.train_critic_v2_contour_a(ds, Path(tmp) / "out", epochs=2)

    def test_dev_cohort_checks_requested_processor_branch_and_full_verify(self) -> None:
        with Scratch() as tmp:
            root = Path(tmp)
            val_dir = root / "val"
            save_snapshot(
                val_dir,
                _snap("V1", "fam_val", cohort="validation"),
                compressed=True,
                subdir="common",
                update_manifest=True,
            )
            train_dir = root / "train"
            for fi in range(30):
                for di in range(5):
                    s = approve_snapshot(
                        _snap(f"D-{fi:02d}-{di}", f"dev_{fi:03d}", cohort="train", text=f"{fi},{di}"),
                        reviewer="alice",
                        review_scope="individual",
                    )
                    save_snapshot(train_dir, s, compressed=True, subdir="dev", update_manifest=False)
            write_sha256sums(train_dir, recursive=True)

            syn_dir = root / "syn"
            dev_cohort.generate_synthetic_crops(syn_dir, count=30, seed=5)
            # Corrupt index 1 (skipped by spot_check=5 step=6, caught by full_verify=True).
            manifest = json.loads((syn_dir / "manifest.json").read_text(encoding="utf-8"))
            corrupt_path = syn_dir / manifest["entries"][1]["file"]
            corrupt_path.write_bytes(b"corrupted-png")
            cnt_spot, _ = dev_cohort.verify_synthetic_dir(syn_dir, spot_check=5, full_verify=False)
            self.assertEqual(cnt_spot, 30)
            with self.assertRaisesRegex(ValueError, "synthetic_crop_sha_mismatch"):
                dev_cohort.verify_synthetic_dir(syn_dir, full_verify=True)

            # 150 rows / 30 families is ready for critic_v2 (min_real=150) but MUST fail l1_lora (min_real=300)!
            with (
                patch(
                    "tools.learning.dev_cohort.verify_synthetic_dir",
                    return_value=(5000, {"available": True, "count": 5000}),
                ),
                self.assertRaisesRegex(ValueError, "l1_lora_readiness_blocked"),
            ):
                dev_cohort.export_dev_bundle(
                    train_dir,
                    syn_dir,
                    root / "bundle_lora",
                    validation_snapshots_dir=val_dir,
                    processor="l1_lora",
                )

    def test_infer_verifies_critic_manifest_sha_and_param_count(self) -> None:
        with Scratch() as tmp:
            mdir = Path(tmp) / "model"
            model = MultiTaskCellCriticV2Model()
            model.save_bundle(mdir)
            loaded, _ = infer.verify_and_load_critic_v2(mdir)
            self.assertEqual(loaded.sha256(), model.sha256())

            # Tamper param_count -> fail closed.
            mpath = mdir / "critic_v2.manifest.json"
            doc = json.loads(mpath.read_text(encoding="utf-8"))
            doc["param_count"] = 1
            mpath.write_text(json.dumps(doc), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "critic_v2_param_count_mismatch"):
                infer.verify_and_load_critic_v2(mdir)

            # Tamper weights -> fail closed.
            model.save_bundle(mdir)
            wpath = mdir / "critic_v2.weights.bin"
            wpath.write_bytes(b"\x00" * len(wpath.read_bytes()))
            with self.assertRaisesRegex(ValueError, "critic_v2_weights_sha_mismatch"):
                infer.verify_and_load_critic_v2(mdir)

    def test_learning_engines_requirements_split_and_safe_index_strategy(self) -> None:
        pins_a = repro.parse_requirements(repro.CONTOUR_A_REQUIREMENTS)
        pins_b = repro.parse_requirements(repro.CONTOUR_B_REQUIREMENTS)
        self.assertIn("lightgbm", pins_a)
        self.assertIn("numpy", pins_a)
        self.assertNotIn("torch", pins_a)
        self.assertNotIn("peft", pins_a)
        self.assertIn("torch", pins_b)
        self.assertIn("peft", pins_b)

        setup_sh = (ROOT / "engines/learning/setup_cpu_env.sh").read_text(encoding="utf-8")
        self.assertNotIn("unsafe-best-match", setup_sh)

        dockerfile = (ROOT / "engines/learning/Dockerfile.train-gpu").read_text(encoding="utf-8")
        self.assertIn('ENTRYPOINT ["python3", "-B", "-m", "tools.learning.train"]', dockerfile)
        self.assertIn("requirements-contour-b-gpu.txt", dockerfile)
        # Verify tools.learning.train CLI accepts the exact flags emitted by build_contour_b_gpu_command.
        cmd = isolate.build_contour_b_gpu_command("/tmp/b", "/tmp/d", "/tmp/o", rank=16)  # noqa: S108  # container paths
        cli_flags = cmd[cmd.index("--branch") :]
        parsed = train._parse_train_args(cli_flags)
        self.assertEqual(parsed.branch, "l1_lora")
        self.assertEqual(parsed.rank, 16)
        self.assertTrue(parsed.rslora)

    def test_authority_rejects_signed_group_or_legacy_reference_before_training(self) -> None:
        with Scratch() as tmp:
            auth, _, _, key = _make_dataset_fixture(
                Path(tmp), verifier_kind="human", status="gold_verified", human_verified=True
            )
            record = auth.records["iss_p0"]
            for scope in (None, "batch", "unspecified"):
                with self.subTest(scope=scope):
                    if scope is None:
                        record.pop("review_scope")
                    else:
                        record["review_scope"] = scope
                    auth.permissions[key]["record"] = sha(record)
                    with self.assertRaisesRegex(ValueError, "individual_review_required"):
                        auth.check("iss_p0", "general", "multitask-critic-v2", set())

    def test_classify_dataset_admission_matrix_fail_closed(self) -> None:
        base_row = {"cohort": "development", "family_id": "f1"}
        error_cases: list[tuple[dict, str]] = [
            ({}, "unverified_training_row"),
            ({"status": "pending"}, "unverified_training_row"),
            ({"status": "gold_verified"}, "individual_review_required"),
            ({"status": "gold_verified", "human_verified": True, "reviewer": "test"}, "individual_review_required"),
            ({"review_scope": "batch", "human_verified": True, "verifier_kind": "human"}, "individual_review_required"),
            ({"verifier_kind": "", "human_verified": None, "status": ""}, "unverified_training_row"),
            ({"verifier_kind": "unknown"}, "unverified_training_row"),
            ({"status": "draft"}, "unverified_training_row"),
            ({"status": "disputed"}, "disallowed_training_row_status:disputed"),
            ({"status": "unreviewed"}, "disallowed_training_row_status:unreviewed"),
        ]
        for extra, expected_err in error_cases:
            with self.subTest(case=extra):
                manifest = {"cohorts": ["development"], "rows": [{**base_row, **extra}]}
                with self.assertRaisesRegex(ValueError, expected_err):
                    classify_dataset_admission(manifest)

        ok_cases: list[tuple[dict, str]] = [
            ({"verifier_kind": "human"}, "human-gold-reviewed"),
            ({"human_verified": True}, "human-gold-reviewed"),
            (
                {"status": "gold_verified", "review_scope": "individual", "human_verified": True, "reviewer": "test"},
                "human-gold-reviewed",
            ),
            ({"verifier_kind": "dual"}, "reviewed-shadow"),
            ({"verifier_kind": "reviewed"}, "reviewed-shadow"),
            ({"status": "reviewed"}, "reviewed-shadow"),
            ({"status": "reviewed_shadow"}, "reviewed-shadow"),
            ({"verifier_kind": "model"}, "model-silver-shadow"),
            ({"human_verified": False}, "model-silver-shadow"),
            ({"status": "silver"}, "model-silver-shadow"),
        ]
        for extra, expected_tier in ok_cases:
            with self.subTest(case=extra):
                manifest = {"cohorts": ["development"], "rows": [{**base_row, **extra}]}
                self.assertEqual(classify_dataset_admission(manifest), expected_tier)

        # Mixed rows: human + dual -> reviewed-shadow; human + unverified -> error; human + model -> model-silver.
        self.assertEqual(
            classify_dataset_admission(
                {
                    "cohorts": ["development"],
                    "rows": [{**base_row, "verifier_kind": "human"}, {**base_row, "verifier_kind": "dual"}],
                }
            ),
            "reviewed-shadow",
        )
        with self.assertRaisesRegex(ValueError, "unverified_training_row"):
            classify_dataset_admission(
                {
                    "cohorts": ["development"],
                    "rows": [{**base_row, "verifier_kind": "human"}, dict(base_row)],
                }
            )
        self.assertEqual(
            classify_dataset_admission(
                {
                    "cohorts": ["development"],
                    "rows": [{**base_row, "verifier_kind": "human"}, {**base_row, "verifier_kind": "model"}],
                }
            ),
            "model-silver-shadow",
        )
        self.assertEqual(
            classify_dataset_admission({"cohorts": ["synthetic"], "rows": [{"cohort": "synthetic"}]}),
            "synthetic-shadow",
        )


if __name__ == "__main__":
    unittest.main()
