"""Unit tests for Quint/TLC/ITF formal specification synchronization."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import unittest

from ops.scratch import Scratch
from tools.security.check_spec_sync import check_spec_sync


class SpecSyncTests(unittest.TestCase):
    def test_spec_matches_migrations_and_contains_all_properties(self) -> None:
        result = check_spec_sync()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["invariants"], 7)
        self.assertEqual(result["liveness_properties"], 2)
        self.assertEqual(result["spec_migration_version"], result["migration_count"])

    def test_rejects_commented_out_or_trivial_true_invariant_and_bad_migrations(self) -> None:
        repo = Path(__file__).resolve().parents[2]
        with Scratch() as tmp:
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
