"""Unit tests for offline RustSec, apps/client, Poppler, and system libarchive security auditing."""

from __future__ import annotations

import unittest
from pathlib import Path

from ops.scratch import Scratch
from tools.security.audit import (
    PINNED_KEY_CRATES,
    PINNED_SECURITY_ADVISORIES,
    _check_offline_advisories,
    _is_version_vulnerable,
    audit_deny_toml,
    run_audit,
)


class SecurityAuditTests(unittest.TestCase):
    def test_audit_passes_in_offline_mode_and_checks_pinned_rustsec_client_and_libarchive(self) -> None:
        report = run_audit(None, require_advisory_db=False, require_active_graph=False)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["vulnerable_advisories_count"], 0)
        self.assertTrue(report["poppler_gpl_free"], report["poppler_violations"])
        self.assertIn("pinned_security_checks", report)

        client = report["client_audit"]
        self.assertTrue(client["present"])
        self.assertTrue(client["ok"], client)
        self.assertTrue(client["deny_toml_ok"], client["deny_errors"])
        self.assertGreater(client["cargo_packages"], 0)
        self.assertEqual(client["forbidden_db_deps"], [])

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
        for field in ("package", "version", "patched_cves", "unconfirmed_cves", "status"):
            self.assertIn(field, libarchive)
        if libarchive["status"] == "ok":
            self.assertIsNotNone(libarchive["version"])
            seen = set(libarchive["patched_cves"]) | set(libarchive["unconfirmed_cves"])
            self.assertEqual(seen, {"CVE-2026-16517", "CVE-2026-124851"})

    def test_strict_mode_fails_closed_when_advisory_db_missing(self) -> None:
        with Scratch() as tmp:
            missing_db = Path(tmp) / "no-such-db"
            report = run_audit(None, advisory_db_root=missing_db)
            self.assertFalse(report["advisory_db_scanned"])
            self.assertFalse(report["ok"], "strict default must fail closed without advisory DB")

    def test_unsound_informational_advisory_is_treated_as_vulnerable(self) -> None:
        with Scratch() as tmp:
            db = Path(tmp) / "advisory-db"
            adv_dir = db / "crates" / "demo-crate"
            adv_dir.mkdir(parents=True)
            (adv_dir / "RUSTSEC-2026-9999.md").write_text(
                "```toml\n"
                "[advisory]\n"
                'id = "RUSTSEC-2026-9999"\n'
                'package = "demo-crate"\n'
                'title = "Memory unsoundness"\n'
                'informational = "unsound"\n'
                "[versions]\n"
                'patched = [">= 1.2.0"]\n'
                "```\n",
                encoding="utf-8",
            )
            (adv_dir / "RUSTSEC-2026-9998.md").write_text(
                "```toml\n"
                "[advisory]\n"
                'id = "RUSTSEC-2026-9998"\n'
                'package = "demo-crate"\n'
                'title = "Unmaintained notice"\n'
                'informational = "unmaintained"\n'
                "[versions]\n"
                "patched = []\n"
                "```\n",
                encoding="utf-8",
            )
            scanned, vuln, info, checked = _check_offline_advisories({"demo-crate": {"1.1.0"}}, db)
            self.assertTrue(scanned)
            self.assertEqual(checked, 2)
            self.assertEqual([e["id"] for e in vuln], ["RUSTSEC-2026-9999"])
            self.assertEqual([e["id"] for e in info], ["RUSTSEC-2026-9998"])

    def test_semver_wildcards_and_expanded_deny_spdx_checks(self) -> None:
        self.assertFalse(_is_version_vulnerable("1.4.2", {"patched": ["1.*"]}))
        self.assertTrue(_is_version_vulnerable("2.0.0", {"patched": ["1.*"]}))
        self.assertFalse(_is_version_vulnerable("0.4.9", {"unaffected": ["0.4.*"]}))
        self.assertTrue(_is_version_vulnerable("0.5.0", {"unaffected": ["0.4.*"]}))

        with Scratch() as tmp:
            bad = Path(tmp) / "deny.toml"
            bad.write_text(
                '[advisories]\nyanked = "warn"\n'
                '[licenses]\nallow = ["MIT", "GPL-3.0-or-later", "SSPL-1.0", "BSL-1.0"]\n'
                '[bans]\nwildcards = "deny"\n'
                '[sources]\nunknown-registry = "deny"\nunknown-git = "warn"\n',
                encoding="utf-8",
            )
            ok, errs = audit_deny_toml(bad)
            self.assertFalse(ok)
            self.assertIn("copyleft_license_allowed:GPL-3.0-or-later", errs)
            self.assertIn("copyleft_license_allowed:SSPL-1.0", errs)
            self.assertIn("copyleft_license_allowed:BSL-1.0", errs)
            self.assertIn("unknown_git_not_denied", errs)
            self.assertIn("yanked_not_denied", errs)


if __name__ == "__main__":
    unittest.main()
