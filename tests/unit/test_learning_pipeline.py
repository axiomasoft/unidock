"""Unit tests for tools/learning/{repro,amendments,evaluate,pipeline,__main__}.py."""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from unittest.mock import patch

from adapters.wire import sha
from ops.scratch import Scratch
from tools.learning import __main__ as cli
from tools.learning import isolate, pipeline, repro
from tools.learning.amendments import FileJournal, load_amendment_bundle
from tools.learning.evaluate import evaluate_predictions


def _build_bundle(
    root: Path,
    *,
    cohort: str = "development",
    processor: str = "multitask-critic-v2",
    purpose: str = "general",
    val_cohort: str = "development",
    val_family: str = "fam_val_1",
) -> tuple[Path, float, str]:
    bundle = root / "bundle"
    orig_dir = bundle / "originals"
    crops_dir = bundle / "crops"
    orig_dir.mkdir(parents=True, exist_ok=True)
    crops_dir.mkdir(parents=True, exist_ok=True)

    raw = b"\x89PNG\r\n\x1a\npage-train-1"
    digest = sha(raw)
    (orig_dir / digest).mkdir(exist_ok=True)
    (orig_dir / digest / "page.png").write_bytes(raw)
    (crops_dir / f"{digest}.png").write_bytes(raw)

    basis_item = {"original": digest, "crop_sha": digest, "box": [0, 0, 192, 48]}
    rec = {
        "purpose": purpose,
        "family": "fam_train_1",
        "split": "train",
        "state": "fixed",
        "author": "alice",
        "reviewer": "bob",
        "target": basis_item,
        "basis": [basis_item],
        "label": "123,45",
        "verifier_kind": "dual",
    }
    rec["proof"] = sha([rec["reviewer"], rec["target"], rec["basis"], rec["label"]])
    issue = "iss_1"
    grant_key = sha([issue, purpose, processor])
    now = 1_700_000_000.0
    permissions = {
        grant_key: {
            "grant_id": "g-dev-1",
            "record": sha(rec),
            "scope": [issue, purpose, processor],
            "issuer": "curator",
            "expires": now + 3600.0,
        }
    }
    origins = {
        digest: {
            "cohort": cohort,
            "family": "fam_train_1",
            "split": "train",
            "address": sha(basis_item),
        }
    }

    val_raw = b"\x89PNG\r\n\x1a\ncrop-val-1"
    val_sha = sha(val_raw)
    (crops_dir / f"{val_sha}.png").write_bytes(val_raw)
    validation = [
        {
            "id": "v1",
            "family": val_family,
            "cohort": val_cohort,
            "split": "validation",
            "crop_sha": val_sha,
            "label": "456,78",
            "is_error": True,
            "address": {"part": "p1", "ref": "row-1"},
        }
    ]
    (bundle / "bundle.json").write_text(
        json.dumps(
            {
                "v": 1,
                "records": {issue: rec},
                "permissions": permissions,
                "origins": origins,
                "validation": validation,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return bundle, now, grant_key


class LearningPipelineTests(unittest.TestCase):
    def test_file_journal_chain_and_tamper_detection(self) -> None:
        with Scratch() as tmp:
            jpath = Path(tmp) / "journal.jsonl"
            journal = FileJournal(jpath)
            self.assertEqual(journal.verify(), [])
            journal.revoke("gk1", actor="admin", grant_id="g1", family="fam1")
            journal.revoke("gk2", actor="admin")
            events = journal.verify()
            self.assertEqual(len(events), 2)
            self.assertEqual(events[0]["grant_id"], "g1")
            self.assertEqual(events[0]["family"], "fam1")

            lines = jpath.read_text(encoding="utf-8").splitlines()
            tampered = lines[0].replace("gk1", "gk9")
            jpath.write_text("\n".join([tampered, *lines[1:]]) + "\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "journal integrity"):
                journal.verify()

    def test_bundle_cohort_guards_fail_closed(self) -> None:
        with Scratch() as tmp:
            root = Path(tmp)
            bad_bundle, now, _ = _build_bundle(root, cohort="regression")
            with self.assertRaisesRegex(ValueError, "cohort_leak"):
                load_amendment_bundle(bad_bundle, clock=lambda: now)

        with Scratch() as tmp:
            root = Path(tmp)
            overlap_bundle, now, _ = _build_bundle(root, val_family="fam_train_1")
            with self.assertRaisesRegex(ValueError, "validation family overlap"):
                load_amendment_bundle(overlap_bundle, clock=lambda: now)

        with Scratch() as tmp:
            root = Path(tmp)
            leak_val, now, _ = _build_bundle(root, val_cohort="evaluation")
            with self.assertRaisesRegex(ValueError, "cohort_leak"):
                load_amendment_bundle(leak_val, clock=lambda: now)

    def test_repro_parse_requirements_and_manifests(self) -> None:
        pins = repro.parse_requirements()
        self.assertGreaterEqual(len(pins), 40)
        for modern in ("torch", "openvino", "onnxruntime", "augraphy", "albumentations", "lightgbm"):
            self.assertIn(modern, pins)
        for legacy in ("tensorflow-cpu", "keras", "ai-edge-litert"):
            self.assertNotIn(legacy, pins)
        self.assertTrue(repro.verify_learning_manifests())

        with Scratch() as tmp:
            bad_req = Path(tmp) / "req.txt"
            bad_req.write_text("numpy>=2.0\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "unpinned"):
                repro.parse_requirements(bad_req)

        self.assertTrue(repro._version_matches("2.6.0+cpu", "2.6.0"))
        self.assertFalse(repro._version_matches("2.6.1+cpu", "2.6.0"))
        self.assertFalse(repro._version_matches(None, "2.6.0"))

    def test_evaluate_predictions_offloading_with_cascade_router(self) -> None:
        items = [
            {
                "id": "a",
                "family": "f1",
                "crop_sha": "s1",
                "label": "12,34",
                "is_error": True,
                "address": {"part": "p1", "ref": "r1"},
            },
            {
                "id": "b",
                "family": "f2",
                "crop_sha": "s2",
                "label": "1234",
                "is_error": False,
                "address": {"part": "p1", "ref": "r2"},
            },
        ]
        base_preds = {
            "s1": [{"p_err": 0.49, "score": 0.51}, 0.2, None],
            "s2": [{"p_err": 0.48, "score": 0.52}, 0.2, None],
        }
        tuned_preds = {
            "s1": [{"p_err": 0.99, "score": 0.99}, 0.2, None],
            "s2": [{"p_err": 0.01, "score": 0.99}, 0.2, None],
        }
        b_reps, b_ok, b_wa, _ = evaluate_predictions("critic_v2", items, base_preds, threshold=0.85)
        t_reps, t_ok, t_wa, _ = evaluate_predictions("critic_v2", items, tuned_preds, threshold=0.85)
        self.assertEqual((b_ok, t_ok, b_wa, t_wa), (1, 2, 0, 0))
        self.assertTrue(all(r.decisions[0].action == "escalate_agent" for r in b_reps))
        self.assertTrue(all(r.decisions[0].action == "accept_local" for r in t_reps))

    def test_end_to_end_pipeline_cycle_mocked_bwrap_and_rollback(self) -> None:
        with Scratch() as tmp:
            root = Path(tmp)
            bundle, now, grant_key = _build_bundle(root)
            ws = root / "ws"
            base_file = root / "base.weights.bin"
            base_file.write_bytes(b"base-weights")

            def _fake_train(_branch, _ds, out_dir, _base=None, **_kw):
                out_dir.mkdir(parents=True, exist_ok=True)
                (out_dir / "critic_v2.weights.bin").write_bytes(b"tuned-weights")
                (out_dir / "critic_v2.manifest.json").write_text('{"ok":true}', encoding="utf-8")
                (out_dir / "fingerprints.json").write_text('["a","b"]', encoding="utf-8")
                (out_dir / "artifact.sha256").write_text("0" * 64 + "\n", encoding="utf-8")
                return {"contour": "A", "wall_s": 0.1, "cpu_s": 0.1, "peak_kib": 1024, "usd8": 0, "hardware_cost": None}

            val_sha = json.loads((bundle / "bundle.json").read_text(encoding="utf-8"))["validation"][0]["crop_sha"]
            infer_calls = []

            def _fake_infer(_op, model_dir, _inputs, out_dir, **_kw):
                out_dir.mkdir(parents=True, exist_ok=True)
                infer_calls.append(Path(model_dir))
                payload = {"p_err": 0.49, "score": 0.51} if len(infer_calls) == 1 else {"p_err": 0.99, "score": 0.99}
                (out_dir / "results.json").write_text(json.dumps({val_sha: [payload, 0.2, None]}), encoding="utf-8")
                return {
                    "contour": "A",
                    "wall_s": 0.05,
                    "cpu_s": 0.05,
                    "peak_kib": 512,
                    "usd8": 0,
                    "hardware_cost": None,
                }

            fake_env_ok = {"ok": True, "python": {"ok": True}, "bwrap": {"ok": True}}
            with (
                patch.object(repro, "verify_reproducibility", return_value=fake_env_ok),
                patch.object(isolate, "train", side_effect=_fake_train),
                patch.object(isolate, "infer", side_effect=_fake_infer),
            ):
                rep = pipeline.cmd_cycle(
                    bundle,
                    ws,
                    branch="critic_v2",
                    base_file=base_file,
                    verify_rollback=True,
                    clock=lambda: now,
                )

            self.assertEqual(rep["train"]["admission"], "reviewed-shadow")
            self.assertTrue(rep["evaluate"]["offloading"]["admitted"])
            self.assertEqual(rep["evaluate"]["offloading"]["offload_reduction_pp"], 100.0)
            self.assertEqual(rep["evaluate"]["offloading"]["tuned_wrong_address"], 0)
            self.assertEqual(rep["rollback"]["grant"], grant_key)
            # Initial epoch, then candidate registration, then revocation.
            self.assertEqual(rep["rollback"]["catalog_epoch"], 3)
            self.assertTrue(rep["rollback"]["resolve_blocked"])
            self.assertEqual(rep["rollback"]["rollback_version"], rep["train"]["base_version"])

            for argv in (
                ["check-env"],
                ["export", "--bundle", "b", "--workspace", "w", "--processor", "multitask-critic-v2"],
                ["train", "--bundle", "b", "--workspace", "w", "--branch", "critic_v2", "--dataset", "d"],
                ["evaluate", "--bundle", "b", "--workspace", "w", "--branch", "critic_v2"],
                ["revoke", "--bundle", "b", "--workspace", "w", "--grant", "g", "--version", "v"],
                ["cycle", "--bundle", "b", "--workspace", "w", "--branch", "critic_v2", "--verify-rollback"],
            ):
                parsed = cli.build_parser().parse_args(argv)
                self.assertEqual(parsed.command, argv[0])


if __name__ == "__main__":
    unittest.main()
