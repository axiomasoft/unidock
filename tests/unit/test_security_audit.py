"""Unit tests for offline RustSec and system libarchive security auditing."""

from __future__ import annotations

import unittest

from tools.security.audit import PINNED_KEY_CRATES, PINNED_SECURITY_ADVISORIES, run_audit


class SecurityAuditTests(unittest.TestCase):
    def test_audit_passes_and_checks_pinned_rustsec_and_libarchive(self) -> None:
        report = run_audit(None)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["vulnerable_advisories_count"], 0)
        self.assertIn("pinned_security_checks", report)

        pinned = report["pinned_security_checks"]
        for crate in PINNED_KEY_CRATES:
            self.assertIn(crate, pinned["key_crates"])
            self.assertTrue(pinned["key_crates"][crate], f"missing crate version for {crate}")

        advs = pinned["advisories"]
        for adv_id, _crate in PINNED_SECURITY_ADVISORIES:
            self.assertIn(adv_id, advs)
            if report["advisory_db_scanned"]:
                self.assertEqual(advs[adv_id]["status"], "patched_or_unaffected", advs[adv_id])
                self.assertEqual(advs[adv_id].get("affected_versions", []), [])

        libarchive = report["system_libarchive"]
        self.assertIn("package", libarchive)
        self.assertIn("version", libarchive)
        self.assertIn("patched_cves", libarchive)
        self.assertIn("unconfirmed_cves", libarchive)
        self.assertIn("status", libarchive)
        if libarchive["status"] == "ok":
            self.assertIsNotNone(libarchive["version"])
            # Every target CVE is explicitly classified as patched or unconfirmed.
            seen = set(libarchive["patched_cves"]) | set(libarchive["unconfirmed_cves"])
            self.assertEqual(seen, {"CVE-2026-16517", "CVE-2026-124851"})


if __name__ == "__main__":
    unittest.main()
