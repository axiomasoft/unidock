"""Unit tests for reader-worker dependency and symbol call-graph isolation."""

from __future__ import annotations

import unittest

from tools.security.sandbox_cga import run_sandbox_cga


class SandboxCgaTests(unittest.TestCase):
    def test_reader_worker_has_no_forbidden_deps_or_symbols(self) -> None:
        report = run_sandbox_cga()
        all_checks = [*report["cargo_tree_checks"], *report.get("render_worker_tree_checks", [])]
        if all(
            not c["ok"] and ("no matching package named" in c.get("error", "") or "No such file" in c.get("error", ""))
            for c in all_checks
        ):
            self.skipTest("offline Cargo cache unavailable in Python-only environment")
        self.assertTrue(report["ok"], report)
        self.assertEqual(len(report["cargo_tree_checks"]), 3)
        for check in report["cargo_tree_checks"]:
            self.assertTrue(check["ok"], check)
            self.assertEqual(check["forbidden"], [], check)
        self.assertEqual(report["binary_symbols"]["forbidden_found"], [])
        self.assertEqual(report["binary_symbols"]["required_missing"], [])


if __name__ == "__main__":
    unittest.main()
