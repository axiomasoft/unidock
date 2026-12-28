"""Offline unit tests for ops.dr_check fail-closed JSON handling and ops.seed timeout."""

import subprocess
import unittest
from unittest.mock import patch

from ops import dr_check, seed


class DrCheckAndSeedTests(unittest.TestCase):
    def test_dr_check_invalid_json_fails_closed(self):
        def fake_psql(_project, sql):
            if "SHOW data_checksums" in sql:
                return "on"
            if "checksum_failures" in sql:
                return "0"
            return ""

        def fake_compose(_project, *args):
            cmd = list(args)
            if "command -v pg_amcheck" in " ".join(cmd):
                return subprocess.CompletedProcess(cmd, 0, stdout="/usr/bin/pg_amcheck\n", stderr="")
            if "pg_amcheck" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")
            if "verify-store" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout="true\n", stderr="")
            if "ready" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout="{broken-json", stderr="")
            if "metrics" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout="not-json", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with (
            patch.object(dr_check, "_psql", side_effect=fake_psql),
            patch.object(dr_check, "_compose", side_effect=fake_compose),
        ):
            report = dr_check.run_dr_check("testproj")
        self.assertFalse(report["ok"])
        self.assertEqual(report["ready"]["error"], "invalid_json")
        self.assertEqual(report["metrics"]["error"], "invalid_json")

    def test_apply_seeds_passes_timeout(self):
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["timeout"] = kwargs.get("timeout")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with patch.object(seed.subprocess, "run", side_effect=fake_run):
            applied = seed.apply_seeds("/nonexistent", timeout=12.5)
        self.assertTrue(applied)
        self.assertEqual(captured["timeout"], 12.5)


if __name__ == "__main__":
    unittest.main()
