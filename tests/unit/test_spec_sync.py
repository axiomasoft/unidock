"""Unit tests for Quint/TLC/ITF formal specification synchronization."""

from __future__ import annotations

import json
import shutil
import unittest
from pathlib import Path

from ops.scratch import Scratch
from tools.security.check_spec_sync import check_spec_sync


class SpecSyncTests(unittest.TestCase):
    def test_spec_matches_migrations_and_contains_all_properties(self) -> None:
        result = check_spec_sync()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["invariants"], 8)
        self.assertEqual(result["liveness_properties"], 3)
        self.assertEqual(result["spec_migration_version"], result["migration_count"])

    @staticmethod
    def _copy_specs(tmp: str) -> Path:
        repo = Path(__file__).resolve().parents[2]
        fake = Path(tmp) / "repo"
        (fake / "specs/itf").mkdir(parents=True)
        (fake / "migrations/pg19").mkdir(parents=True)
        for rel in (
            "specs/core_safety.qnt",
            "specs/core_safety.cfg",
            "specs/fault_profiles.json",
            "specs/itf/core_safety_traces.json",
            "migrations/pg19/SHA256SUMS",
        ):
            shutil.copy2(repo / rel, fake / rel)
        return fake

    def test_rejects_missing_epoch_and_document_progress_guards(self) -> None:
        with Scratch() as tmp:
            fake = self._copy_specs(tmp)
            qnt_path = fake / "specs/core_safety.qnt"
            qnt = qnt_path.read_text(encoding="utf-8")
            cfg_path = fake / "specs/core_safety.cfg"
            cfg = cfg_path.read_text(encoding="utf-8")
            prop = "EventualDocumentTermination"
            cfg_path.write_text(cfg.replace(f"PROPERTY {prop}", rf"\* PROPERTY {prop}"), encoding="utf-8")
            self.assertFalse(check_spec_sync(fake)["ok"])
            cfg_path.write_text(cfg, encoding="utf-8")
            qnt_path.write_text(qnt.replace("analysisEpoch.get(j) == epoch,", "// stale lease"), encoding="utf-8")
            self.assertFalse(check_spec_sync(fake)["ok"])
            qnt_path.write_text(qnt.replace(f"temporal {prop}", "temporal commentedOut"), encoding="utf-8")
            self.assertFalse(check_spec_sync(fake)["ok"])
            trivial = qnt.replace(f"temporal {prop}", f"temporal {prop} = always(true)\n  temporal unused")
            qnt_path.write_text(trivial, encoding="utf-8")
            self.assertFalse(check_spec_sync(fake)["ok"])

    def test_rejects_commented_out_or_trivial_true_invariant_and_bad_migrations(self) -> None:
        repo = Path(__file__).resolve().parents[2]
        with Scratch() as tmp:
            fake = self._copy_specs(tmp)
            qnt = (fake / "specs/core_safety.qnt").read_text(encoding="utf-8")
            qnt_trivial = qnt.replace(
                "val FenceMonotonicity: bool =\n    Jobs.forall(j => jobFence.get(j) >= maxObservedFence.get(j))",
                "/* val FenceMonotonicity: bool = false */\n  val FenceMonotonicity: bool = true",
            )
            (fake / "specs/core_safety.qnt").write_text(qnt_trivial, encoding="utf-8")
            res = check_spec_sync(fake)
            self.assertFalse(res["ok"])
            self.assertTrue(any("trivially true" in e for e in res["errors"]), res["errors"])

            # Restore valid qnt, break fault_profiles schema and ITF init action
            shutil.copy2(repo / "specs/core_safety.qnt", fake / "specs/core_safety.qnt")
            (fake / "specs/fault_profiles.json").write_text('{"schema": "wrong/0"}', encoding="utf-8")
            itf = json.loads((fake / "specs/itf/core_safety_traces.json").read_text(encoding="utf-8"))
            itf["traces"][0]["states"][0]["action"] = "NotInit"
            (fake / "specs/itf/core_safety_traces.json").write_text(json.dumps(itf), encoding="utf-8")
            res2 = check_spec_sync(fake)
            self.assertFalse(res2["ok"])
            self.assertTrue(any("fault_profiles.json schema mismatch" in e for e in res2["errors"]), res2["errors"])
            self.assertTrue(any("must start with action 'init'" in e for e in res2["errors"]), res2["errors"])


if __name__ == "__main__":
    unittest.main()
