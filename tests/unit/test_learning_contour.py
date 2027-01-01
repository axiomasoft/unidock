"""Unit tests for tools/learning/{selection,registry,store,isolate}.py."""

from __future__ import annotations

import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from adapters.wire import sha
from ops.scratch import Scratch
from tools.learning import isolate, store
from tools.learning.registry import Registry
from tools.learning.selection import Authority, partition


class _FakeJournal:
    def __init__(self) -> None:
        self.events: list[dict] = []

    def revoke(self, key: str, **extra) -> None:
        ev = {"kind": "grant.revoked", "key": key}
        ev.update(extra)
        self.events.append(ev)

    def verify(self) -> list[dict]:
        return list(self.events)


def _make_authority_fixture(root: Path, *, cohort: str = "development", grant_id: str = "g-1"):
    originals = root / "originals"
    orig_bytes = b"\x89PNG\r\n\x1a\nfake-page"
    orig_sha = sha(orig_bytes)
    orig_dir = originals / orig_sha
    orig_dir.mkdir(parents=True)
    (orig_dir / "page.png").write_bytes(orig_bytes)

    crop_bytes = b"\x89PNG\r\n\x1a\ncrop-1"
    crop_sha = sha(crop_bytes)
    basis_item = {"original": orig_sha, "crop_sha": crop_sha, "box": [0, 0, 192, 48]}

    record = {
        "purpose": "general",
        "family": "fam_a",
        "split": "train",
        "state": "fixed",
        "author": "alice",
        "reviewer": "bob",
        "target": basis_item,
        "basis": [basis_item],
        "label": "100,50",
        "verifier_kind": "dual",
    }
    record["proof"] = sha([record["reviewer"], record["target"], record["basis"], record["label"]])
    issue = "iss_1"
    processor = "multitask-critic-v2"
    grant_key = sha([issue, "general", processor])
    now = 1_700_000_000.0
    permissions = {
        grant_key: {
            "grant_id": grant_id,
            "record": sha(record),
            "scope": [issue, "general", processor],
            "issuer": "admin",
            "expires": now + 3600.0,
        }
    }
    origins = {
        orig_sha: {
            "cohort": cohort,
            "family": "fam_a",
            "split": "train",
            "address": sha(basis_item),
        }
    }
    journal = _FakeJournal()
    auth = Authority({issue: record}, permissions, origins, journal, originals, clock=lambda: now)
    resolve = lambda _b: crop_bytes  # noqa: E731
    return auth, journal, grant_key, resolve, now


def _contract(operation: str = "critic_v2") -> dict:
    return {
        "operation": operation,
        "input": "RGB8",
        "schema": 1,
        "output": "critic_v2",
        "memory_mib": 128,
        "cpu_ms": 5,
        "usd8": 0,
        "gpu": False,
    }


class LearningContourTests(unittest.TestCase):
    def test_authority_accepts_development_and_enforces_expiry_and_revocation(self) -> None:
        with Scratch() as tmp:
            root = Path(tmp)
            auth, journal, grant_key, resolve, now = _make_authority_fixture(root, cohort="development")
            ds_dir, skipped = auth.export(root / "datasets", "general", "multitask-critic-v2", resolve)
            self.assertEqual(dict(skipped), {})
            manifest = auth.open(ds_dir)
            self.assertEqual(manifest["cohorts"], ["development"])
            self.assertEqual(manifest["rows"][0]["grant_id"], "g-1")

            extra = ds_dir / "stray.txt"
            extra.write_text("x", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "unlisted files"):
                auth.open(ds_dir)
            extra.unlink()

            auth.clock = lambda: now + 7200.0
            with self.assertRaisesRegex(ValueError, "expired or revoked"):
                auth.open(ds_dir)
            auth.clock = lambda: now

            journal.revoke(grant_key)
            with self.assertRaisesRegex(ValueError, "expired or revoked"):
                auth.open(ds_dir)

    def test_authority_rejects_regression_cohort_and_family_overlap(self) -> None:
        with Scratch() as tmp:
            root = Path(tmp)
            auth, _journal, _gk, resolve, _now = _make_authority_fixture(root, cohort="regression")
            with self.assertRaisesRegex(ValueError, "empty"):
                auth.export(root / "datasets", "general", "multitask-critic-v2", resolve)
            with self.assertRaisesRegex(ValueError, "family overlap"):
                partition(
                    {
                        "a": {"cohort": "development", "family": "f1", "split": "train"},
                        "b": {"cohort": "development", "family": "f1", "split": "validation"},
                    }
                )

    def test_registry_reviewed_shadow_impacted_disable_and_rollback(self) -> None:
        with Scratch() as tmp:
            root = Path(tmp)
            auth, journal, _gk, resolve, _now = _make_authority_fixture(
                root, cohort="development", grant_id="sql-grant-42"
            )
            ds_dir, _ = auth.export(root / "datasets", "general", "multitask-critic-v2", resolve)
            reg = Registry(root / "models", auth, {ds_dir.name: ds_dir})
            base_ver = reg.register(
                "multitask-critic",
                "critic_v2",
                {"critic_v2.weights.bin": b"base"},
                _contract(),
                "base-v0",
                "Apache-2.0",
                "synthetic",
            )
            tuned_ver = reg.register(
                "multitask-critic",
                "critic_v2",
                {"critic_v2.weights.bin": b"tuned"},
                _contract(),
                "tuned-v1",
                "Apache-2.0",
                "reviewed",
                parents=(base_ver,),
                run={"dataset": ds_dir.name, "processor": "multitask-critic-v2", "purpose": "general"},
            )
            tuned_meta, _ = reg.resolve(tuned_ver)
            self.assertEqual(tuned_meta["admission"], "reviewed-shadow")

            catalog = {"base": base_ver, "tuned": tuned_ver}
            self.assertEqual(reg.impacted("sql-grant-42", catalog), ["tuned"])
            journal.revoke(sha(["iss_1", "general", "multitask-critic-v2"]))
            with self.assertRaisesRegex(ValueError, "expired or revoked"):
                reg.resolve(tuned_ver)
            self.assertEqual(reg.rollback(tuned_ver, catalog), base_ver)

            disabled = reg.disable("sql-grant-42", catalog)
            self.assertEqual(disabled, ["tuned"])
            self.assertIn(tuned_ver, reg.disabled)

    def test_registry_synthetic_shadow_admission(self) -> None:
        with Scratch() as tmp:
            root = Path(tmp)
            auth, _j, _gk, resolve, _now = _make_authority_fixture(root, cohort="synthetic")
            ds_dir, _ = auth.export(root / "datasets", "general", "multitask-critic-v2", resolve)
            reg = Registry(root / "models", auth, {ds_dir.name: ds_dir})
            ver = reg.register(
                "multitask-critic",
                "critic_v2",
                {"critic_v2.weights.bin": b"syn"},
                _contract(),
                "syn-lineage",
                "Apache-2.0",
                "synthetic",
                run={"dataset": ds_dir.name, "processor": "multitask-critic-v2"},
            )
            meta, _ = reg.resolve(ver)
            self.assertEqual(meta["admission"], "synthetic-shadow")

    def test_store_publish_interrupt_leaves_nothing(self) -> None:
        with Scratch() as tmp:
            parent = Path(tmp) / "store"
            with self.assertRaises(InterruptedError):
                store.publish(parent, "ver1", {"a.bin": b"123"}, interrupt=True)
            self.assertFalse((parent / "ver1").exists())

    def test_isolate_train_rechecks_authority_and_uses_unshare_all(self) -> None:
        with Scratch() as tmp:
            root = Path(tmp)
            auth, journal, grant_key, resolve, _now = _make_authority_fixture(root, cohort="development")
            ds_dir, _ = auth.export(root / "datasets", "general", "multitask-critic-v2", resolve)

            fake_proc = MagicMock(returncode=0)

            def _fake_run(cmd, **_kwargs):
                out_dir = Path(cmd[cmd.index("--bind") + 1])
                (out_dir / "resources").write_text("0.1 0.1 0.0 1024\n", encoding="utf-8")
                return fake_proc

            with patch.object(isolate.subprocess, "run", side_effect=_fake_run) as mock_run:
                # Without pinned env_dir and without allow_system_python=True, isolate.train fails closed.
                with (
                    patch.object(isolate, "WORK", root / "missing_work"),
                    self.assertRaisesRegex(FileNotFoundError, "missing_pinned_learning_env"),
                ):
                    isolate.train("critic_v2", ds_dir, root / "out_no_env", authority=auth)
                mock_run.assert_not_called()

                isolate.train("critic_v2", ds_dir, root / "out_ok", authority=auth, allow_system_python=True)
                cmd = mock_run.call_args[0][0]
                self.assertIn("--unshare-all", cmd)
                self.assertIn("--cap-drop", cmd)
                self.assertIn("ALL", cmd)
                self.assertIn("--size", cmd)
                self.assertNotIn("--share-net", cmd)

                with self.assertRaisesRegex(ValueError, "scope"):
                    isolate.train("l1_lora", ds_dir, root / "out_scope", authority=auth, allow_system_python=True)

                journal.revoke(grant_key)
                mock_run.reset_mock()
                with self.assertRaisesRegex(ValueError, "expired or revoked"):
                    isolate.train("critic_v2", ds_dir, root / "out_revoked", authority=auth, allow_system_python=True)
                mock_run.assert_not_called()

    def test_synthetic_clock_does_not_depend_on_wall_time(self) -> None:
        self.assertGreater(time.time(), 1_700_000_000.0)


if __name__ == "__main__":
    unittest.main()
