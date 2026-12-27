"""Unit tests for security, audit, statistical, and telemetry release gates."""

from __future__ import annotations

from pathlib import Path
import unittest

from ops.scratch import Scratch
from tools.eval import stats, table_audit, telemetry
from tools.security import audit as sec_audit

ROOT = Path(__file__).resolve().parents[2]


class SecurityAuditTests(unittest.TestCase):
    def test_repo_deny_and_lockfile_audit_pass(self) -> None:
        report = sec_audit.run_audit(report_path=None, require_advisory_db=False, require_active_graph=False)
        self.assertTrue(report["deny_toml_ok"], report["deny_errors"])
        self.assertTrue(report["lockfile_ok"], report["lockfile_errors"])
        self.assertEqual(report["vulnerable_advisories_count"], 0, report["vulnerable_advisories"])
        self.assertTrue(report["ok"])

    def test_lockfile_rejects_pii_training_and_non_ru(self) -> None:
        with Scratch() as folder:
            bad = Path(folder) / "lockfile.toml"
            bad.write_text(
                '[meta]\nschema = "legal-lockfile/1"\n'
                '[code]\nno_copyleft_gpl_in_core = true\n'
                '[data.leak]\nlicense = "internal"\npii_classification = "pii"\n'
                'fz152_localization = "US"\ntraining_allowed = true\n',
                encoding="utf-8",
            )
            ok, errs = sec_audit.audit_lockfile(bad)
            self.assertFalse(ok)
            self.assertIn("fz152_non_ru_localization:leak", errs)
            self.assertIn("pii_training_forbidden:leak", errs)

    def test_deny_toml_rejects_gpl(self) -> None:
        with Scratch() as folder:
            bad = Path(folder) / "deny.toml"
            bad.write_text(
                '[licenses]\nallow = ["MIT", "GPL-3.0"]\n'
                '[bans]\nwildcards = "warn"\n'
                '[sources]\nunknown-registry = "warn"\n',
                encoding="utf-8",
            )
            ok, errs = sec_audit.audit_deny_toml(bad)
            self.assertFalse(ok)
            self.assertIn("copyleft_license_allowed:GPL-3.0", errs)
            self.assertIn("wildcards_not_denied", errs)
            self.assertIn("unknown_registry_not_denied", errs)

    def test_semver_version_matching(self) -> None:
        self.assertFalse(sec_audit._is_version_vulnerable("0.4.3", {"patched": [">=0.4.2"]}))
        self.assertTrue(sec_audit._is_version_vulnerable("0.4.1", {"patched": [">=0.4.2"]}))
        self.assertFalse(sec_audit._is_version_vulnerable("1.2.3", {"unaffected": ["<1.5.0"]}))
        self.assertTrue(sec_audit._is_version_vulnerable("1.6.0", {"patched": [">=1.7.0"]}))
        self.assertFalse(sec_audit._is_version_vulnerable("1.3.5", {"patched": ["^1.3.2"]}))


class TableAuditTests(unittest.TestCase):
    def test_blake3_official_vectors(self) -> None:
        ok, errs = table_audit.verify_blake3_vectors()
        self.assertTrue(ok, errs)

    def test_four_way_audit_and_mutation_score_one(self) -> None:
        report = table_audit.run_table_audit(report_path=None)
        self.assertTrue(report["ok"], report)
        self.assertTrue(report["token_preservation"]["ok"])
        self.assertEqual(report["crash_injection"]["detection_rate"], 1.0)
        self.assertEqual(report["validator_mutations"]["mutation_score"], 1.0)
        self.assertTrue(report["four_rep_consistency"]["ok"])

    def test_token_preservation_detects_drop(self) -> None:
        res = table_audit.audit_token_preservation(["a", "10", "шт"], ["a", "10"])
        self.assertFalse(res["ok"])
        self.assertEqual(res["missing"], {"шт": 1})


class StatisticalGateTests(unittest.TestCase):
    def test_krippendorff_alpha_high_and_low(self) -> None:
        a = [f"c{i % 5}" for i in range(60)]
        b = list(a)
        b[12] = "c4"
        high = stats.krippendorff_alpha_ci([a, b], level="nominal", n_boot=500, seed=42)
        self.assertGreaterEqual(high["ci_low"], 0.800)
        self.assertTrue(high["passes_gate"])

        noisy_b = [f"c{(i + (1 if i % 2 == 0 else 0)) % 5}" for i in range(60)]
        low = stats.krippendorff_alpha_ci([a, noisy_b], level="nominal", n_boot=500, seed=42)
        self.assertLess(low["ci_low"], 0.800)
        self.assertFalse(low["passes_gate"])

    def test_clopper_pearson_zero_of_60(self) -> None:
        cp = stats.clopper_pearson_ci(0, 60, alpha=0.05)
        expected_one_sided = 1.0 - (0.05 ** (1.0 / 60.0))
        self.assertAlmostEqual(cp["upper_one_sided"], expected_one_sided, places=4)
        self.assertAlmostEqual(cp["upper_one_sided"], 0.0487, places=3)
        self.assertEqual(cp["lower_two_sided"], 0.0)
        self.assertGreater(cp["upper_two_sided"], cp["upper_one_sided"])

    def test_cluster_bootstrap_deterministic(self) -> None:
        recs = [
            {"family_id": f"f{i}", "stratum": "xlsx" if i < 10 else "scan", "val": 1.0 if i % 3 else 0.5}
            for i in range(20)
        ]
        r1 = stats.cluster_bootstrap_by_family(recs, lambda xs: sum(x["val"] for x in xs) / len(xs), n_boot=500, seed=7)
        r2 = stats.cluster_bootstrap_by_family(recs, lambda xs: sum(x["val"] for x in xs) / len(xs), n_boot=500, seed=7)
        self.assertEqual(r1, r2)
        self.assertEqual(r1["n_families"], 20)
        self.assertLessEqual(r1["ci_low"], r1["estimate"])
        self.assertLessEqual(r1["estimate"], r1["ci_high"])

    def test_needleman_wunsch_aligned_f1(self) -> None:
        exact = stats.needleman_wunsch_aligned_f1(["a", "b", "c"], ["a", "b", "c"])
        self.assertEqual(exact["f1"], 1.0)
        self.assertEqual((exact["tp"], exact["fp"], exact["fn"]), (3, 0, 0))

        ins_del = stats.needleman_wunsch_aligned_f1(["a", "b", "c", "d"], ["a", "x", "b", "d"])
        self.assertEqual(ins_del["tp"], 3)
        self.assertEqual(ins_del["fp"], 1)
        self.assertEqual(ins_del["fn"], 1)
        self.assertAlmostEqual(ins_del["f1"], 0.75, places=6)

        swap = stats.needleman_wunsch_aligned_f1(["a", "b", "c"], ["a", "z", "c"])
        self.assertEqual((swap["tp"], swap["fp"], swap["fn"]), (2, 1, 1))
        self.assertAlmostEqual(swap["f1"], 2.0 / 3.0, places=6)

        empty = stats.needleman_wunsch_aligned_f1([], [])
        self.assertTrue(empty["empty_exact"])
        self.assertIsNone(empty["f1"])

    def test_stats_fail_closed_on_unpairable_and_cross_stratum_family(self) -> None:
        with self.assertRaisesRegex(ValueError, "insufficient_pairable_units"):
            stats.krippendorff_alpha([["a", "b"]])
        with self.assertRaisesRegex(ValueError, "insufficient_pairable_units"):
            stats.krippendorff_alpha([[None, None], [None, None]])
        with self.assertRaisesRegex(ValueError, "insufficient_pairable_units"):
            stats.krippendorff_alpha([["a", None], [None, "b"]])
        with self.assertRaisesRegex(ValueError, "family_in_multiple_strata"):
            stats.cluster_bootstrap_by_family(
                [
                    {"family_id": "dup_fam", "stratum": "xlsx", "val": 1.0},
                    {"family_id": "dup_fam", "stratum": "scan", "val": 0.0},
                ],
                lambda xs: sum(x["val"] for x in xs) / len(xs),
                n_boot=50,
            )


class TelemetryTests(unittest.TestCase):
    def test_telemetry_computation_and_schema(self) -> None:
        events = [
            {"sha256": "1" * 64, "family_id": "famA", "revision_id": "rev1", "bytes": 100},
            {"sha256": "1" * 64, "family_id": "famA", "revision_id": "rev1", "bytes": 100},
            {"sha256": "2" * 64, "family_id": "famA", "revision_id": "rev2", "bytes": 100},
            {"sha256": "3" * 64, "family_id": "famB", "revision_id": "rev1", "bytes": 200},
        ]
        payload = telemetry.compute_host_telemetry(
            events,
            window_start="2026-12-01T00:00:00Z",
            window_end="2026-12-25T00:00:00Z",
            stored_bytes=250,
            economics={
                "fixed_cost_usd8": 400,
                "var_new_usd8": 100,
                "var_repeat_usd8": 20,
                "baseline_doc_cost_usd8": 150,
                "total_spend_usd8": 400,
                "accepted_docs": 4,
            },
        )
        self.assertEqual(payload["N"], 4)
        self.assertEqual(payload["unique_sha_count"], 3)
        self.assertEqual(payload["unique_family_count"], 2)
        self.assertAlmostEqual(payload["r_sha"], 0.25, places=6)
        self.assertAlmostEqual(payload["r_fam"], 0.5, places=6)
        self.assertAlmostEqual(payload["c_rev"], 1.5, places=6)
        self.assertAlmostEqual(payload["disk_expansion_ratio"], 0.5, places=6)
        self.assertAlmostEqual(payload["r_star"], 0.625, places=6)
        self.assertEqual(payload["cpa_usd8"], 100)


if __name__ == "__main__":
    unittest.main()
