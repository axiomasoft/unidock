"""Model registration, gated promotion and reload across interruptions."""

from __future__ import annotations

import json
import math
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from adapters.ocr.engines.model_loader import ModelBundleLoader, ModelLoadError, ReloadableModelBundle
from ops.scratch import Scratch
from tests.unit.test_learning_pipeline import _build_bundle
from tests.unit.test_ml_platform_plugins import _make_calibration_dataset
from tools.learning import pipeline
from tools.learning.amendments import catalog_to_versions, load_workspace_state, save_workspace_state
from tools.learning.contracts import TrainingSpec
from tools.learning.gates import PersistedRolloutManager, PromotionContext, default_promotion_chain
from tools.learning.offload import PROTECTED_ERROR_CLASSES, ClassEvalSample, HolmBonferroniReport, holm_bonferroni_gate
from tools.learning.registry import Registry, Version


def _direct_spec(path: Path, name: str, family: str = "calibration") -> TrainingSpec:
    return TrainingSpec.from_dict(
        {
            "schema": "training-spec/1",
            "model_family": family,
            "experiment_id": name,
            "dataset": {"dataset_dir": str(path)},
            "execution": {"isolated": False},
            "gates": {"require_repro": False, "require_offload": False},
        }
    )


def _checked(ws: Path, sha: str) -> PromotionContext:
    families = {f"family_{i}": 1 for i in range(250)}
    return PromotionContext(
        model_family="calibration",
        workspace=ws,
        candidate_version=sha,
        stable_version=None,
        repro_report={"ok": True},
        offload_samples=[ClassEvalSample(cls, 2, 0, len(families), families) for cls in PROTECTED_ERROR_CLASSES],
    )


class RolloutEvidenceTests(unittest.TestCase):
    def test_no_validation_cannot_advance_even_with_optional_offload_gate(self):
        with Scratch() as tmp:
            root = Path(tmp)
            bundle, now, _ = _build_bundle(root)
            path = bundle / "bundle.json"
            contents = json.loads(path.read_text())
            contents.pop("validation")
            path.write_text(json.dumps(contents))
            base = root / "base.weights.bin"
            base.write_bytes(b"base")
            spec = TrainingSpec.from_dict(
                {
                    "schema": "training-spec/1",
                    "model_family": "critic_v2",
                    "experiment_id": "no-validation",
                    "dataset": {"bundle_dir": str(bundle)},
                    "base_model": {"base_file": str(base)},
                    "gates": {"require_repro": False, "require_offload": False, "advance_rollout": True},
                }
            )
            with patch.object(pipeline, "_run_plugin_training", return_value=({"weights.bin": b"test"}, {}, {})):
                result = pipeline.run_experiment(spec, root / "ws", clock=lambda: now)
            self.assertIsNone(result["evaluate"])
            self.assertEqual(result["promotion"]["stage"], "shadow")
            self.assertIn("missing_offload_evaluation", result["promotion"]["blocking_reasons"])
            self.assertIsNone(result["promotion"]["active_version"])
            self.assertEqual(ModelBundleLoader(root / "ws").load_bundle().loaded_versions, {})

    def test_summary_or_skipped_gate_never_generates_evidence(self):
        for summary in [None, {"admitted": True}, {"admitted": "false"}]:
            with self.subTest(summary=summary), Scratch() as tmp:
                ctx = PromotionContext(
                    model_family="calibration",
                    workspace=Path(tmp),
                    candidate_version="a" * 64,
                    stable_version=None,
                    gate_flags={"require_repro": False, "require_offload": False},
                    offload_summary=summary,
                )
                for _ in range(3):
                    result = default_promotion_chain().evaluate(ctx, advance_rollout=True)
                self.assertEqual(result.stage, "shadow")
                self.assertTrue(result.blocking_reasons)
                self.assertIsNone(result.active_version)

    def test_lower_level_rollout_rejects_empty_success_report(self):
        with Scratch() as tmp:
            mgr = PersistedRolloutManager.load(tmp, "calibration", candidate_sha="a" * 64)
            self.assertEqual(mgr.advance(HolmBonferroniReport(True, True, 0.05, 200, (), ()))["stage"], "shadow")

    def test_stopped_direct_run_writes_candidate_inactive(self):
        with Scratch() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            chain = default_promotion_chain()
            with patch.object(chain, "evaluate", side_effect=InterruptedError), self.assertRaises(InterruptedError):
                pipeline.run_experiment(_direct_spec(_make_calibration_dataset(root), "first"), ws, gate_chain=chain)
            state = load_workspace_state(ws)
            self.assertIn("calibration-tuned", state["catalog"])
            self.assertIsNone(state["rollouts"]["calibration"]["active_sha"])
            self.assertEqual(ModelBundleLoader(ws).load_bundle().loaded_versions, {})

    def test_legacy_shadow_cannot_become_stable_for_next_candidate(self):
        with Scratch() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            dataset = _make_calibration_dataset(root)
            result = pipeline.run_experiment(_direct_spec(dataset, "legacy"), ws)
            sha = result["tuned_version"]["version"]
            state = load_workspace_state(ws)
            state["rollouts"]["calibration"].update(stable_sha=sha, active_sha=sha)
            save_workspace_state(ws, state)
            mgr = PersistedRolloutManager.load(ws, "calibration", candidate_sha=sha, stable_sha=sha)
            with self.subTest("resume legacy"):
                self.assertIsNone(mgr.manager.active_sha)
            result = pipeline.run_experiment(_direct_spec(dataset, "next"), ws)
            self.assertIsNone(result["promotion"]["active_version"])
            self.assertIsNone(load_workspace_state(ws)["rollouts"]["calibration"]["stable_sha"])
            self.assertEqual(ModelBundleLoader(ws).load_bundle().loaded_versions, {})

    def test_subsequent_candidate_keeps_live_version_through_crash_and_failed_gates(self):
        with Scratch() as tmp:
            root = Path(tmp)
            dataset = _make_calibration_dataset(root)
            ws = root / "ws"
            current = pipeline.run_experiment(_direct_spec(dataset, "good"), ws)["tuned_version"]
            chain = default_promotion_chain()
            ctx = _checked(ws, current["version"])
            for _ in range(3):
                decision = chain.evaluate(ctx, advance_rollout=True)
            self.assertTrue(decision.promoted)
            loader = ModelBundleLoader(ws)
            self.assertIsNotNone(loader.load_bundle().meta_scorer)
            with patch.object(chain, "evaluate", side_effect=InterruptedError), self.assertRaises(InterruptedError):
                pipeline.run_experiment(_direct_spec(dataset, "stopped"), ws, gate_chain=chain)
            interrupted = load_workspace_state(ws)
            self.assertNotEqual(interrupted["catalog"]["calibration-tuned"], current)
            self.assertEqual(interrupted["catalog"]["calibration-stable"], current)
            self.assertEqual(loader.load_bundle().loaded_versions["calibration-stable"]["version"], current["version"])
            failed = pipeline.run_experiment(_direct_spec(dataset, "failed"), ws)
            self.assertFalse(failed["promotion"]["promoted"])
            self.assertEqual(failed["promotion"]["active_version"], current["version"])
            self.assertEqual(loader.load_bundle().loaded_versions["calibration-stable"]["version"], current["version"])

    def test_reload_observes_promotion_and_rollback(self):
        with Scratch() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            result = pipeline.run_experiment(_direct_spec(_make_calibration_dataset(root), "candidate"), ws)
            hot = ReloadableModelBundle(ModelBundleLoader(ws))
            self.assertEqual(hot.get().loaded_versions, {})
            ctx = _checked(ws, result["tuned_version"]["version"])
            for stage in ("canary_5", "canary_20", "promoted"):
                epoch = hot.get().catalog_epoch
                decision = default_promotion_chain().evaluate(ctx, advance_rollout=True)
                self.assertEqual(decision.stage, stage)
                self.assertGreater(hot.get().catalog_epoch, epoch)
            self.assertIsNotNone(hot.get().meta_scorer)
            mgr = PersistedRolloutManager.load(ws, "calibration", candidate_sha=ctx.candidate_version)
            mgr.verify_or_rollback("b" * 64, regression_detected=True)
            self.assertEqual(hot.get().loaded_versions, {})

    def test_authority_revocation_invalidates_loaded_model(self):
        with Scratch() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            pipeline.run_experiment(_direct_spec(_make_calibration_dataset(root), "candidate"), ws)
            hot = ReloadableModelBundle(ModelBundleLoader(ws), catalog_keys=["calibration-tuned"])
            self.assertIsNotNone(hot.get().meta_scorer)
            catalog = catalog_to_versions(load_workspace_state(ws)["catalog"])
            reg = Registry(ws / "models", None, {})
            reg.disabled.add(catalog["calibration-tuned"])
            reg._persist_revocations(catalog=catalog, disabled_keys=("calibration-tuned",))
            with self.assertRaisesRegex(ModelLoadError, "version_revoked"):
                hot.get()

    def test_reject_synthetic_tsr_manifest_with_unrelated_rows(self):
        with Scratch() as tmp:
            root = Path(tmp)
            dataset = _make_calibration_dataset(root)
            with (
                patch("tools.learning.experiments._execute_direct_train") as train,
                self.assertRaisesRegex(ValueError, "tsr_manifest_rows"),
            ):
                pipeline.run_experiment(_direct_spec(dataset, "fake-rows", "tsr_edges"), root / "ws")
            train.assert_not_called()

    def test_failed_reevaluation_rolls_back_even_when_protected_samples_pass(self):
        with Scratch() as tmp:
            ws = Path(tmp)
            ctx = _checked(ws, "a" * 64)
            chain = default_promotion_chain()
            for _ in range(3):
                chain.evaluate(ctx, advance_rollout=True)
            ctx = replace(ctx, offload_summary={"admitted": False})
            denied = chain.evaluate(ctx, advance_rollout=True)
            self.assertFalse(denied.promoted)
            self.assertEqual(denied.stage, "rolled_back")
            self.assertIsNone(denied.active_version)

    def test_conflicting_duplicates_cannot_mask_failed_class(self):
        with Scratch() as tmp:
            ctx = _checked(Path(tmp), "a" * 64)
            samples = list(ctx.offload_samples or ())
            wrong = next(s for s in samples if s.class_name == "wrong_address")
            ctx = replace(ctx, offload_samples=[replace(wrong, tuned_errors=1), *samples])
            denied = default_promotion_chain().evaluate(ctx, advance_rollout=True)
            self.assertEqual(denied.stage, "shadow")
            self.assertTrue(denied.blocking_reasons)

    def test_old_manager_cannot_overwrite_a_new_candidate(self):
        with Scratch() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            dataset = _make_calibration_dataset(root)
            a = pipeline.run_experiment(_direct_spec(dataset, "a"), ws)["tuned_version"]
            stale = PersistedRolloutManager.load(ws, "calibration", candidate_sha=a["version"])
            b = pipeline.run_experiment(_direct_spec(dataset, "b"), ws)["tuned_version"]
            with self.assertRaisesRegex(ValueError, "stale_rollout_state"):
                stale.save()
            with self.assertRaisesRegex(ValueError, "stale_rollout_candidate"):
                default_promotion_chain().evaluate(_checked(ws, a["version"]), advance_rollout=True)
            self.assertEqual(load_workspace_state(ws)["rollouts"]["calibration"]["candidate_sha"], b["version"])

    def test_revocation_targets_version_without_republishing_stale_catalog(self):
        for changed in ("a-tuned", "b-tuned"):
            with self.subTest(changed=changed), Scratch() as tmp:
                ws = Path(tmp)
                stale = {"a-tuned": Version("engine", "a", "1" * 64), "b-tuned": Version("engine", "b", "2" * 64)}
                state = load_workspace_state(ws)
                state["catalog"] = {name: v.to_dict() for name, v in stale.items()}
                save_workspace_state(ws, state)
                reg = Registry(ws / "models", None, {})
                reg.disabled.add(stale["a-tuned"])
                # Different writer replaces one catalog key and preserves the old A as a stable alias.
                state["catalog"]["a-stable"] = stale["a-tuned"].to_dict()
                current = Version("engine", stale[changed].task, "3" * 64)
                state["catalog"][changed] = current.to_dict()
                state["rollouts"][current.task] = {"candidate_sha": current.version}
                state["catalog_epoch"] += 1
                save_workspace_state(ws, state)
                reg._persist_revocations(
                    catalog=stale, disabled_keys=("a-tuned",), rollbacks={"a-tuned": stale["b-tuned"]}
                )
                saved = load_workspace_state(ws)
                self.assertEqual(saved["catalog"][changed], current.to_dict())
                self.assertEqual(saved["rollouts"], state["rollouts"])
                self.assertTrue(saved["catalog"]["a-stable"]["revoked"])
                self.assertIn(stale["a-tuned"].to_dict(), saved["disabled_versions"])
                self.assertNotIn("a-tuned", saved["revoked_versions"])
                self.assertGreater(saved["catalog_epoch"], state["catalog_epoch"])

    def test_invalid_marginals_never_enable_rollout(self):
        for counts in [(0, 0, 0), (0, -1, 250), (1000, 0, 250), (0, 0, 249), (False, 0, 250), (0, 0.0, 250)]:
            with self.subTest(counts=counts), Scratch() as tmp:
                ws = Path(tmp)
                samples = [
                    ClassEvalSample(cls, *counts, {str(i): 1 for i in range(250)}) for cls in PROTECTED_ERROR_CLASSES
                ]
                decision = default_promotion_chain().evaluate(
                    replace(_checked(ws, "a" * 64), offload_samples=samples), advance_rollout=True
                )
                self.assertEqual(decision.stage, "shadow")
                self.assertTrue(decision.blocking_reasons)
                self.assertIsNone(decision.active_version)

    def test_valid_family_counts_and_paired_contingency_table_required(self):
        with Scratch() as tmp:
            samples = list(_checked(Path(tmp), "a" * 64).offload_samples or ())
            first = samples[0]
            for bad in (
                replace(first, family_counts={**first.family_counts, "family_0": True}),
                replace(first, family_counts={**first.family_counts, "family_0": 1.0}),
                replace(first, family_counts={**first.family_counts, "": 1}, n_raw=251),
                replace(first, b_only_errors=2),
                replace(first, t_only_errors=0),
                replace(first, b_only_errors=1, t_only_errors=0),
                replace(first, b_only_errors=-1, t_only_errors=0),
                replace(first, b_only_errors=2, t_only_errors=False),
                replace(first, b_only_errors=3, t_only_errors=1),
                replace(first, baseline_errors=240, tuned_errors=240, b_only_errors=20, t_only_errors=20),
            ):
                with self.subTest(case=bad.b_only_errors):
                    checked = holm_bonferroni_gate([bad, *samples[1:]])
                    self.assertFalse(checked.admitted)
                    self.assertFalse(checked.shadow_exit_allowed)
                    self.assertTrue(checked.blocking_reasons)

    def test_gate_thresholds_cannot_be_weakened(self):
        with Scratch() as tmp:
            samples = _checked(Path(tmp), "a" * 64).offload_samples
            for key, values in (
                ("fwer_alpha", [math.nan, math.inf, 0, -1, 0.1]),
                ("min_n_eff", [math.nan, -math.inf, 199, True]),
                ("max_wrong_address", [1, math.nan]),
                ("m_max_per_family", [True, math.nan]),
            ):
                for value in values:
                    with self.subTest(key=key, value=value):
                        report = holm_bonferroni_gate(samples, **{key: value})
                        self.assertFalse(report.admitted)
                        self.assertTrue(report.blocking_reasons)
                        json.dumps(report.to_dict(), allow_nan=False)
            self.assertTrue(holm_bonferroni_gate(samples, fwer_alpha=0.01, min_n_eff=250).admitted)

    def test_repeated_families_affect_precision_not_empirical_error_rates(self):
        with Scratch() as tmp:
            samples = list(_checked(Path(tmp), "a" * 64).offload_samples or ())
            families = {str(i): 4 for i in range(250)}
            samples[0] = ClassEvalSample("comma", 250, 300, 1000, families)
            report = holm_bonferroni_gate(samples)
            self.assertTrue(report.admitted)
            result = report.class_results[0]
            self.assertEqual(result.n_eff, 250)
            self.assertAlmostEqual(result.raw_p_value, 0.10529263627714824, places=12)
