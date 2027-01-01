"""End-to-end tests for TrainerRegistry plugins, FiLM/log_vars gradients, TrainingSpec v1, PromotionGates, and ModelBundleLoader bridge."""

from __future__ import annotations

import hashlib
import io
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw

from adapters.ocr.cascade.post_calibration import BetaCalibrator, TreeEnsembleMetaScorer
from adapters.ocr.cascade.scoring import META_FEATURE_NAMES, load_scoring_artifacts
from adapters.ocr.engines.critic_v2 import MultiTaskCellCriticV2Model
from adapters.ocr.engines.model_loader import ModelBundleLoader, ModelLoadError, ModelLoadPolicy
from adapters.wire import sha
from ops.scratch import Scratch
from tools.learning import __main__ as cli_main
from tools.learning import pipeline
from tools.learning.amendments import load_workspace_state
from tools.learning.contracts import EvalMetrics, ModelFamilySpec, TrainingSpec, TrainMetrics
from tools.learning.gates import (
    PersistedRolloutManager,
    PromotionContext,
    default_promotion_chain,
)
from tools.learning.offload import PROTECTED_ERROR_CLASSES, ClassEvalSample
from tools.learning.registry import Registry
from tools.learning.synthetic_train import build_synthetic_tsr_dataset
from tools.learning.trainers import (
    MultiTaskCellCriticV2Plugin,
    PpOcrLoraPlugin,
    TrainerRegistry,
    default_trainer_registry,
)


def _make_critic_dataset(root: Path, *, cohort: str = "development", verifier_kind: str = "human") -> Path:
    ds = root / "critic_ds"
    ds.mkdir(parents=True, exist_ok=True)
    rows = []
    for i in range(10):
        is_err = i % 2 == 0
        im = Image.new("RGB", (192, 48), (245, 245, 245))
        draw = ImageDraw.Draw(im)
        if is_err:
            draw.line((12, 24, 180, 24), fill=(210, 40, 40), width=4)
        else:
            draw.text((20, 14), f"{100 + i},00", fill=(20, 20, 20))
        fname = f"c{i}.png"
        fpath = ds / fname
        im.save(fpath, format="PNG")
        digest = sha(fpath.read_bytes())
        rows.append(
            {
                "issue": f"iss_{i}",
                "file": fname,
                "split": "train",
                "family_id": f"dev_fam_{i}",
                "cohort": cohort,
                "verifier_kind": verifier_kind,
                "human_verified": verifier_kind == "human",
                "status": "gold_verified" if verifier_kind == "human" else "silver",
                "review_scope": "individual" if verifier_kind == "human" else "unspecified",
                "reviewer": "test" if verifier_kind == "human" else None,
                "target": {"crop_sha": digest},
                "label": f"{100 + i},00",
                "y1": f"{100 + i}.00" if is_err else f"{100 + i},00",
                "y2": f"{100 + i},00",
                "is_error": is_err,
                "ctc_stats": {
                    "min_margin": 0.15 if is_err else 0.90,
                    "mean_margin": 0.25 if is_err else 0.92,
                    "mean_entropy": 1.8 if is_err else 0.1,
                    "mean_confidence": 0.55 if is_err else 0.97,
                },
                "defects": {"comma_vs_dot": int(is_err), "stamp_occlusion": int(is_err)},
            }
        )
    (ds / "manifest.json").write_text(
        json.dumps(
            {
                "v": 1,
                "purpose": "general",
                "processor": "multitask-critic-v2",
                "cohorts": [cohort],
                "epochs": 8,
                "lr": 0.2,
                "rows": rows,
            }
        ),
        encoding="utf-8",
    )
    return ds


def _make_calibration_dataset(root: Path) -> Path:
    ds = root / "cal_ds"
    ds.mkdir(parents=True, exist_ok=True)
    rows = []
    for f in range(12):
        for k in range(4):
            ok = 1 if (f + k) % 3 != 0 else 0
            rows.append(
                {
                    "family_id": f"cal_dev_{f:03d}",
                    "cohort": "development",
                    "verifier_kind": "human",
                    "human_verified": True,
                    "status": "gold_verified",
                    "review_scope": "individual",
                    "reviewer": "test",
                    "modality": "pdf_scan",
                    "criticality": "critical_numeric",
                    "is_correct": ok,
                    "loss": "0.00" if ok else "1.00",
                    "features": {
                        name: (0.94 if ok else 0.28) if name == "word_conf_min" else 0.0 for name in META_FEATURE_NAMES
                    },
                }
            )
    (ds / "manifest.json").write_text(
        json.dumps(
            {
                "processor": "confidence-calibration",
                "cohorts": ["development"],
                "krippendorff_alpha": "0.920",
                "min_child_samples": 4,
                "rows": rows,
            }
        ),
        encoding="utf-8",
    )
    return ds


class _DummyCustomPlugin:
    """5th custom model family plugin proving zero core edits are needed to add families."""

    spec = ModelFamilySpec(
        family_id="custom_demo",
        display_name="Custom Demo Family",
        processor="custom-demo-proc",
        engine="custom-engine",
        task="custom_task",
        operation="custom_op",
        output_type="custom_out",
        infer_op="custom_infer",
        contour="A",
        required_artifacts=("custom_weights.json",),
        readiness_min_real=1,
        readiness_min_families=1,
        readiness_min_n_eff=1,
    )

    def train(
        self, dataset_dir: Path, out_dir: Path, *, base_model_dir=None, hyperparams=None, seed: int = 20261224
    ) -> TrainMetrics:
        del dataset_dir, base_model_dir
        out_dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"seed": seed, "hp": dict(hyperparams or {})}, sort_keys=True).encode("utf-8")
        (out_dir / "custom_weights.json").write_bytes(payload)
        digest = hashlib.sha256(payload).hexdigest()
        return TrainMetrics(
            model_family=self.spec.family_id,
            contour="A",
            sample_count=1,
            primary_sha256=digest,
            artifact_shas={"custom_weights.json": digest},
            metrics={"custom_score": 1.0},
        )

    def infer(self, model_dir: Path, inputs_dir: Path, out_dir: Path) -> dict:
        del model_dir, inputs_dir, out_dir
        return {}

    def evaluate(self, validation_items, base_preds, tuned_preds, *, threshold: float = 0.85) -> EvalMetrics:
        del base_preds, tuned_preds, threshold
        return EvalMetrics(self.spec.family_id, len(validation_items), True, offloading={"admitted": True})

    def validate_artifacts(self, artifact_dir: Path, *, strict: bool = False) -> dict[str, bytes]:
        del strict
        return {"custom_weights.json": (artifact_dir / "custom_weights.json").read_bytes()}

    def collect_base_files(self, base_file: Path) -> dict[str, bytes]:
        return {"custom_weights.json": base_file.read_bytes()}


class MlPlatformPluginsAndBridgeTests(unittest.TestCase):
    def test_critic_v2_updates_film_and_log_vars_deterministically(self) -> None:
        with Scratch() as tmp:
            root = Path(tmp)
            ds = _make_critic_dataset(root, cohort="synthetic", verifier_kind="human")
            base_model = MultiTaskCellCriticV2Model(precision="fp32")
            plugin = MultiTaskCellCriticV2Plugin()
            m1 = plugin.train(ds, root / "out1", hyperparams={"epochs": 8, "lr": 0.25, "polish_steps": 10})
            m2 = plugin.train(ds, root / "out2", hyperparams={"epochs": 8, "lr": 0.25, "polish_steps": 10})
            self.assertEqual(m1.primary_sha256, m2.primary_sha256)

            trained = MultiTaskCellCriticV2Model.from_canonical_bytes(
                (root / "out1/critic_v2.weights.bin").read_bytes()
            )
            self.assertNotEqual(trained.film_gamma_b, base_model.film_gamma_b)
            self.assertNotEqual(trained.film_beta_b, base_model.film_beta_b)
            self.assertNotEqual(trained.film_scale_w, base_model.film_scale_w)
            self.assertNotEqual(trained.log_vars, base_model.log_vars)

    def test_registry_lists_all_4_families_and_l1_lora_declares_stub(self) -> None:
        treg = default_trainer_registry()
        self.assertEqual(set(treg.list_ids()), {"critic_v2", "tsr_edges", "calibration", "l1_lora"})
        self.assertTrue(PpOcrLoraPlugin.spec.contract_stub)
        self.assertEqual(PpOcrLoraPlugin.spec.implementation_status, "contour_b_stub")

        parser = cli_main.build_parser()
        for fam in ("critic_v2", "tsr_edges", "calibration", "l1_lora"):
            ns = parser.parse_args(["train", "--bundle", "b", "--workspace", "w", "--branch", fam, "--dataset", "d"])
            self.assertEqual(ns.branch, fam)

        buf = io.StringIO()
        with patch("sys.stdout", buf):
            rc = cli_main.main(["list-models"])
        self.assertEqual(rc, 0)
        listed = json.loads(buf.getvalue())
        self.assertEqual(listed["schema"], "trainer-registry/1")
        self.assertEqual(len(listed["models"]), 4)

    def test_training_spec_schema_validation_and_custom_5th_plugin(self) -> None:
        with self.assertRaisesRegex(ValueError, "training-spec/1 schema error"):
            TrainingSpec.from_dict(
                {
                    "schema": "training-spec/1",
                    "experiment_id": "../bad",
                    "model_family": "critic_v2",
                    "dataset": {"dataset_dir": "/x"},
                }
            )
        with self.assertRaisesRegex(ValueError, "training-spec/1 schema error"):
            TrainingSpec.from_dict(
                {"schema": "training-spec/1", "experiment_id": "ok-1", "model_family": "critic_v2", "dataset": {}}
            )

        with Scratch() as tmp:
            root = Path(tmp)
            ds = root / "custom_ds"
            ds.mkdir()
            (ds / "manifest.json").write_text(json.dumps({"cohorts": ["synthetic"], "rows": []}), encoding="utf-8")
            ws = root / "ws"
            spec = TrainingSpec.from_dict(
                {
                    "schema": "training-spec/1",
                    "experiment_id": "exp-custom-1",
                    "model_family": "custom_demo",
                    "dataset": {"dataset_dir": str(ds)},
                    "hyperparams": {"alpha": 0.5},
                    "execution": {"isolated": False},
                    "gates": {"require_repro": False, "require_offload": False},
                }
            )
            custom_reg = TrainerRegistry([*default_trainer_registry().all(), _DummyCustomPlugin()])
            rep = pipeline.run_experiment(spec, ws, trainer_registry=custom_reg)
            self.assertEqual(rep["model_family"], "custom_demo")
            self.assertEqual(rep["spec_sha256"], spec.sha256())
            self.assertEqual(rep["promotion"]["blocking_reasons"], ["unevaluated_direct_dataset"])
            self.assertFalse(rep["promotion"]["promoted"])
            self.assertIsNone(rep["promotion"]["active_version"])
            state = load_workspace_state(ws)
            self.assertIn("custom_demo-tuned", state["catalog"])
            self.assertIsNone(state["rollouts"]["custom_demo"]["active_sha"])

    def test_promotion_gates_and_persisted_rollout_state_across_restarts(self) -> None:
        with Scratch() as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            fams = {f"f{i}": 1 for i in range(250)}
            good_samples = [
                ClassEvalSample(
                    cls,
                    5,
                    2 if cls != "wrong_address" else 0,
                    250,
                    fams,
                    b_only_errors=4 if cls != "wrong_address" else 5,
                    t_only_errors=1 if cls != "wrong_address" else 0,
                )
                for cls in PROTECTED_ERROR_CLASSES
            ]
            chain = default_promotion_chain()
            ctx = PromotionContext(
                model_family="critic_v2",
                workspace=ws,
                candidate_version="a" * 64,
                stable_version="b" * 64,
                repro_report={"ok": True},
                canary_inputs={"baseline_cer": 0.030, "tuned_cer": 0.031, "canary_lines": 200},
                offload_samples=good_samples,
                gate_flags={"require_repro": True, "require_canary": True, "require_offload": True},
            )
            d1 = chain.evaluate(ctx, advance_rollout=True)
            self.assertEqual(d1.stage, "canary_5")
            self.assertFalse(d1.promoted)
            d2 = chain.evaluate(ctx, advance_rollout=True)
            self.assertEqual(d2.stage, "canary_20")
            d3 = chain.evaluate(ctx, advance_rollout=True)
            self.assertEqual(d3.stage, "promoted")
            self.assertTrue(d3.promoted)

            # Reload persisted rollout state on restart and trigger SHA-mismatch rollback.
            reloaded = PersistedRolloutManager.load(ws, "critic_v2", candidate_sha="a" * 64, stable_sha="b" * 64)
            self.assertEqual(reloaded.manager.stage, "promoted")
            rb = reloaded.verify_or_rollback("c" * 64)
            self.assertTrue(rb["rolled_back"])
            reloaded2 = PersistedRolloutManager.load(ws, "critic_v2", candidate_sha="a" * 64, stable_sha="b" * 64)
            self.assertEqual(reloaded2.manager.stage, "rolled_back")
            self.assertEqual(reloaded2.manager.active_sha, "b" * 64)

    def test_end_to_end_train_register_load_bundle_and_revoke_for_all_cpu_families(self) -> None:
        with Scratch() as tmp:
            root = Path(tmp)
            ws = root / "ws"

            # 1) CriticV2 (human gold development -> human-gold-reviewed -> default ModelBundleLoader passes!)
            critic_ds = _make_critic_dataset(root, cohort="development", verifier_kind="human")
            critic_spec = TrainingSpec.from_dict(
                {
                    "schema": "training-spec/1",
                    "experiment_id": "e2e-critic",
                    "model_family": "critic_v2",
                    "dataset": {"dataset_dir": str(critic_ds)},
                    "hyperparams": {"epochs": 6, "lr": 0.2, "polish_steps": 5},
                    "execution": {"isolated": False},
                    "gates": {"require_repro": False, "require_offload": False},
                }
            )
            # Run via CLI `run-spec`!
            spec_path = root / "critic_spec.json"
            spec_path.write_text(json.dumps(critic_spec.to_dict()), encoding="utf-8")
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = cli_main.main(["run-spec", str(spec_path), "--workspace", str(ws)])
            self.assertEqual(rc, 1)
            critic_rep = json.loads(buf.getvalue())
            self.assertEqual(critic_rep["admission"], "human-gold-reviewed")
            self.assertFalse(critic_rep["promotion"]["promoted"])
            self.assertIsNone(critic_rep["promotion"]["active_version"])
            self.assertEqual(critic_rep["promotion"]["blocking_reasons"], ["unevaluated_direct_dataset"])

            # 2) Confidence Calibrator (human gold development -> human-gold-reviewed -> ModelBundleLoader + scoring!)
            cal_ds = _make_calibration_dataset(root)
            cal_spec = TrainingSpec.from_dict(
                {
                    "schema": "training-spec/1",
                    "experiment_id": "e2e-cal",
                    "model_family": "calibration",
                    "dataset": {"dataset_dir": str(cal_ds)},
                    "execution": {"isolated": False},
                    "gates": {"require_repro": False, "require_offload": False},
                }
            )
            cal_rep = pipeline.run_experiment(cal_spec, ws)
            self.assertEqual(cal_rep["admission"], "human-gold-reviewed")

            # 3) TSR Edges (synthetic -> synthetic-shadow -> ModelBundleLoader with allow_synthetic_shadow=True!)
            tsr_ds = root / "tsr_ds"
            build_synthetic_tsr_dataset(tsr_ds, sample_count=60, n_families=6)
            tsr_spec = TrainingSpec.from_dict(
                {
                    "schema": "training-spec/1",
                    "experiment_id": "e2e-tsr",
                    "model_family": "tsr_edges",
                    "dataset": {"dataset_dir": str(tsr_ds)},
                    "execution": {"isolated": False},
                    "gates": {"require_repro": False, "require_offload": False},
                }
            )
            tsr_rep = pipeline.run_experiment(tsr_spec, ws)
            self.assertEqual(tsr_rep["admission"], "synthetic-shadow")

            # Default policy loads human-gold critic_v2 + calibration cleanly and rejects synthetic tsr_edges.
            gold_bundle = ModelBundleLoader(ws).load_bundle(["critic_v2-tuned", "calibration-tuned"])
            self.assertIsInstance(gold_bundle.critic_v2, MultiTaskCellCriticV2Model)
            self.assertIsNotNone(gold_bundle.meta_scorer)
            self.assertIsNotNone(gold_bundle.post_calibrator)
            self.assertIsNotNone(gold_bundle.certificates)
            scorer, post_cal = load_scoring_artifacts(gold_bundle)
            self.assertIsInstance(scorer, TreeEnsembleMetaScorer)
            self.assertIsInstance(post_cal, BetaCalibrator)

            with self.assertRaisesRegex(ModelLoadError, "admission_rejected"):
                ModelBundleLoader(ws).load_bundle(["tsr_edges-tuned"])

            # Direct run-spec never promotes -> default rollout-aware load_bundle() stays empty (fail-closed).
            unpromoted = ModelBundleLoader(ws, policy=ModelLoadPolicy(allow_synthetic_shadow=True)).load_bundle()
            self.assertEqual(unpromoted.loaded_versions, {})
            self.assertIsNone(unpromoted.critic_v2)
            self.assertIsNone(unpromoted.meta_scorer)
            self.assertIsNone(unpromoted.tsr_edge_model)

            full_bundle = ModelBundleLoader(
                ws, policy=ModelLoadPolicy(allow_synthetic_shadow=True, resolve_rollout_active=False)
            ).load_bundle()
            self.assertIsNotNone(full_bundle.tsr_edge_model)
            self.assertIsNotNone(full_bundle.critic_v2)
            self.assertIsNotNone(full_bundle.meta_scorer)

            # Revoke critic_v2-tuned in state -> ModelBundleLoader rejects fail-closed!
            state = load_workspace_state(ws)
            reg = Registry(ws / "models", None, {}, state_path=ws / "state.json")
            from tools.learning.amendments import catalog_to_versions

            cat = catalog_to_versions(state["catalog"])
            reg.disabled.add(cat["critic_v2-tuned"])
            next_epoch = state["catalog_epoch"] + 1
            reg._persist_revocations(catalog=cat, disabled_keys=("critic_v2-tuned",), catalog_epoch=next_epoch)
            with self.assertRaisesRegex(ModelLoadError, "version_revoked"):
                ModelBundleLoader(ws).load_bundle(["critic_v2-tuned"])
            # A different family remains loadable in the new epoch.
            cal_only = ModelBundleLoader(ws, policy=ModelLoadPolicy(min_catalog_epoch=next_epoch)).load_bundle(
                ["calibration-tuned"]
            )
            self.assertEqual(cal_only.catalog_epoch, next_epoch)
            self.assertIsNotNone(cal_only.meta_scorer)

    def test_gate_chain_failure_matrix_to_model_loader_never_loads_candidate(self) -> None:
        with Scratch() as tmp:
            ws = Path(tmp) / "ws"
            reg = Registry(ws / "models", None, {}, state_path=ws / "state.json")
            contract = {
                "operation": "critic_v2",
                "input": "RGB8",
                "schema": 1,
                "output": "critic_v2",
                "memory_mib": 128,
                "cpu_ms": 5,
                "usd8": 0,
                "gpu": False,
            }
            m_stable = MultiTaskCellCriticV2Model(temperature_a=1.0)
            m_stable.b_a = -0.3
            m_cand = MultiTaskCellCriticV2Model(temperature_a=1.3)
            m_cand.b_a = 0.8
            v_stable = reg.register(
                "multitask-critic",
                "critic_v2",
                {
                    "critic_v2.weights.bin": m_stable.to_canonical_bytes(),
                    "critic_v2.manifest.json": (json.dumps(m_stable.metadata_dict(), sort_keys=True) + "\n").encode(
                        "utf-8"
                    ),
                },
                contract,
                "stable",
                "Apache-2.0",
                "dev",
                admission="human-gold-reviewed",
            )
            v_cand = reg.register(
                "multitask-critic",
                "critic_v2",
                {
                    "critic_v2.weights.bin": m_cand.to_canonical_bytes(),
                    "critic_v2.manifest.json": (json.dumps(m_cand.metadata_dict(), sort_keys=True) + "\n").encode(
                        "utf-8"
                    ),
                },
                contract,
                "cand",
                "Apache-2.0",
                "dev",
                admission="human-gold-reviewed",
            )

            gate_failures: list[tuple[str, dict]] = [
                (
                    "readiness",
                    {"gate_flags": {"require_readiness": True, "require_repro": False, "require_offload": False}},
                ),
                (
                    "repro",
                    {"repro_report": {"ok": False}, "gate_flags": {"require_repro": True, "require_offload": False}},
                ),
                (
                    "domain_gap",
                    {"gate_flags": {"require_domain_gap": True, "require_repro": False, "require_offload": False}},
                ),
                (
                    "canary",
                    {
                        "canary_inputs": {"baseline_cer": 0.01, "tuned_cer": 0.08, "canary_lines": 200},
                        "gate_flags": {"require_canary": True, "require_repro": False, "require_offload": False},
                    },
                ),
                (
                    "offload",
                    {
                        "offload_summary": {"admitted": False},
                        "gate_flags": {"require_repro": False, "require_offload": True},
                    },
                ),
            ]
            chain = default_promotion_chain()
            for gate_name, kwargs in gate_failures:
                for stable_ver in (v_stable.version, None):
                    with self.subTest(gate=gate_name, has_stable=stable_ver is not None):
                        state = {
                            "v": 1,
                            "catalog_epoch": 1,
                            "catalog": {
                                "critic_v2-stable": v_stable.to_dict(),
                                "critic_v2-cand": v_cand.to_dict(),
                            },
                            "rollouts": {},
                        }
                        (ws / "state.json").write_text(json.dumps(state), encoding="utf-8")
                        ctx = PromotionContext(
                            model_family="critic_v2",
                            workspace=ws,
                            candidate_version=v_cand.version,
                            stable_version=stable_ver,
                            **kwargs,
                        )
                        dec = chain.evaluate(ctx, advance_rollout=True)
                        self.assertFalse(dec.promoted)
                        self.assertEqual(dec.active_version, stable_ver)
                        saved_rollout = load_workspace_state(ws)["rollouts"]["critic_v2"]
                        self.assertEqual(saved_rollout["active_sha"], stable_ver)
                        self.assertNotEqual(saved_rollout["active_sha"], "None")

                        bundle = ModelBundleLoader(ws).load_bundle()
                        if stable_ver is None:
                            self.assertEqual(bundle.loaded_versions, {})
                            self.assertIsNone(bundle.critic_v2)
                        else:
                            self.assertEqual(list(bundle.loaded_versions.keys()), ["critic_v2-stable"])
                            self.assertEqual(bundle.loaded_versions["critic_v2-stable"]["version"], v_stable.version)

            # None, empty string, missing active_sha, and non-Mapping rollout entries all block fail-closed.
            bad_entries: list[tuple[str, object]] = [
                ("none", {"candidate_sha": v_cand.version, "active_sha": None}),
                ("empty", {"candidate_sha": v_cand.version, "active_sha": ""}),
                ("missing_key", {"candidate_sha": v_cand.version}),
                ("non_mapping", "corrupted"),
            ]
            for label, bad_entry in bad_entries:
                with self.subTest(bad_rollout=label):
                    state = {
                        "v": 1,
                        "catalog_epoch": 1,
                        "catalog": {"critic_v2-cand": v_cand.to_dict()},
                        "rollouts": {"critic_v2": bad_entry},
                    }
                    (ws / "state.json").write_text(json.dumps(state), encoding="utf-8")
                    self.assertEqual(ModelBundleLoader(ws).load_bundle().loaded_versions, {})
                    reloaded = PersistedRolloutManager.load(
                        ws, "critic_v2", candidate_sha=v_cand.version, stable_sha=None
                    )
                    self.assertIsNone(reloaded.manager.active_sha)

            # Passing all gates with advance_rollout=False and no stable still leaves active_sha=None.
            state = {
                "v": 1,
                "catalog_epoch": 1,
                "catalog": {"critic_v2-cand": v_cand.to_dict()},
                "rollouts": {},
            }
            (ws / "state.json").write_text(json.dumps(state), encoding="utf-8")
            pass_ctx = PromotionContext(
                model_family="critic_v2",
                workspace=ws,
                candidate_version=v_cand.version,
                stable_version=None,
                repro_report={"ok": True},
                offload_summary={"admitted": True},
                gate_flags={"require_repro": True, "require_offload": True},
            )
            no_adv = chain.evaluate(pass_ctx, advance_rollout=False)
            self.assertFalse(no_adv.promoted)
            self.assertIsNone(no_adv.active_version)
            self.assertIsNone(load_workspace_state(ws)["rollouts"]["critic_v2"]["active_sha"])
            self.assertEqual(ModelBundleLoader(ws).load_bundle().loaded_versions, {})


if __name__ == "__main__":
    unittest.main()
