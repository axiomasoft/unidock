"""Unit tests for reader-worker and pdf-render-worker dependency, symbol, and DT_NEEDED isolation."""

from __future__ import annotations

import unittest

from tools.security.sandbox_cga import (
    _find_forbidden_shared_libs,
    _parse_dt_needed,
    _scan_nm_outputs,
    run_sandbox_cga,
)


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
        self.assertEqual(len(report["render_worker_tree_checks"]), 3)
        for check in all_checks:
            self.assertTrue(check["ok"], check)
            self.assertEqual(check["forbidden"], [], check)
        self.assertEqual(report["binary_symbols"]["forbidden_found"], [])
        self.assertEqual(report["binary_symbols"]["required_missing"], [])
        self.assertEqual(report["binary_symbols"]["forbidden_libs"], [])
        self.assertEqual(report["render_worker_symbols"]["forbidden_found"], [])
        self.assertEqual(report["render_worker_symbols"]["required_missing"], [])
        self.assertEqual(report["render_worker_symbols"]["forbidden_libs"], [])

    def test_scan_nm_catches_defined_rust_stdlib_and_undefined_libc_symbols(self) -> None:
        defined_out = (
            "0000000000123400 T std::process::Command::new\n"
            "0000000000123500 T std::net::TcpStream::connect\n"
        )
        undef_out = (
            "                 U prctl@GLIBC_2.2.5\n"
            "                 U execve@GLIBC_2.2.5\n"
            "                 U socket@GLIBC_2.2.5\n"
        )
        forbidden, missing = _scan_nm_outputs(
            undef_out, defined_out, required_symbols=("memfd_create", "prctl")
        )
        self.assertIn("std::process::Command", forbidden)
        self.assertIn("std::net::TcpStream", forbidden)
        self.assertIn("execve", forbidden)
        self.assertIn("socket", forbidden)
        self.assertEqual(missing, ["memfd_create"])

    def test_dt_needed_parser_catches_forbidden_shared_libraries(self) -> None:
        sample = (
            " 0x0000000000000001 (NEEDED) Shared library: [libc.so.6]\n"
            " 0x0000000000000001 (NEEDED) Shared library: [libssl.so.3]\n"
            " 0x0000000000000001 (NEEDED) Shared library: [libpoppler.so.134]\n"
        )
        needed = _parse_dt_needed(sample)
        self.assertEqual(needed, ["libc.so.6", "libpoppler.so.134", "libssl.so.3"])
        self.assertEqual(_find_forbidden_shared_libs(needed), ["libpoppler.so.134", "libssl.so.3"])


if __name__ == "__main__":
    unittest.main()
