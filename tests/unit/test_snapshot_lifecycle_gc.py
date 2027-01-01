"""Unit tests for T25: migration 016 invariants, RunRetentionPolicy, veto compare, scale telemetry, and /v1/control/storage."""

from __future__ import annotations

import hashlib
import json
import threading
import unittest
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path

import jsonschema

from adapters.host.review import ControlStore, SnapshotArchiveReviewStore, create_review_server
from ops import doctor
from ops.run_store import (
    CLEAN_MODE_SUMMARY,
    DiagnosticRunStore,
    RunMetrics,
    RunRetentionPolicy,
    compare_runs,
    select_best_run,
)
from ops.scale_telemetry import build_monthly_partition_plan, estimate_scale_projection
from ops.scratch import Scratch
from tools.eval.snapshots import save_snapshot

ROOT = Path(__file__).resolve().parents[2]
CTRL_SCHEMA = json.loads((ROOT / "schemas/host/v1/control-api.json").read_text(encoding="utf-8"))
SNAP_SUMS = ROOT / "corpus/snapshots/SHA256SUMS"


class SnapshotLifecycleAndScaleTests(unittest.TestCase):
    def test_clean_vs_diagnostic_retention_and_ttl_gold_protection(self) -> None:
        sums_before = hashlib.sha256(SNAP_SUMS.read_bytes()).hexdigest()
        now = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
        old = now - timedelta(days=45)
        with Scratch() as tmp:
            store = DiagnosticRunStore(
                Path(tmp) / "runs",
                RunRetentionPolicy(
                    pass_clean_mode=CLEAN_MODE_SUMMARY,
                    clean_ttl_days=14,
                    fail_or_gap_ttl_days=30,
                    max_total_bytes=16_384,
                ),
            )
            clean_rec = store.record_run(
                doc_id="DOC-1",
                run_id="run-clean",
                outcome="clean",
                metrics=RunMetrics(matched_blocks=20, duration_ms=120),
                engine_versions={"reader": "0.1.0"},
                artifacts={"crops/p1.png": b"x" * 2048, "diff.json": b"{}"},
                created_at=old,
            )
            self.assertEqual(clean_rec.artifact_count, 0)
            self.assertLessEqual(clean_rec.total_bytes, 2048)

            diag_rec = store.record_run(
                doc_id="DOC-2",
                run_id="run-gap",
                outcome="gap",
                metrics=RunMetrics(native_gaps=2),
                artifacts={"crops/cell.png": b"p" * 512, "ocr_votes.json": b'{"a":"1"}'},
                created_at=old,
            )
            self.assertEqual(diag_rec.artifact_count, 2)

            pinned_rec = store.record_run(
                doc_id="DOC-3",
                run_id="run-pinned",
                outcome="fail",
                ref_status="gold_verified",
                pinned=True,
                artifacts={"diff.json": b'{"d":1}'},
                created_at=old,
            )
            self.assertEqual(pinned_rec.artifact_count, 1)

            # First sweep evicts expired clean; keeps unverified gap and pinned fail.
            rep1 = store.enforce_retention(now=now)
            self.assertEqual(rep1["evicted_ttl"], ["DOC-1/run-clean"])
            remaining_ids = {r["run_id"] for r in store.list_runs()}
            self.assertEqual(remaining_ids, {"run-gap", "run-pinned"})

            # After marking DOC-2/run-gap gold_verified, TTL sweep removes it while keeping pinned.
            store.mark_gold_verified("DOC-2", "run-gap")
            rep2 = store.enforce_retention(now=now)
            self.assertEqual(rep2["evicted_ttl"], ["DOC-2/run-gap"])
            self.assertEqual({r["run_id"] for r in store.list_runs()}, {"run-pinned"})

        self.assertEqual(hashlib.sha256(SNAP_SUMS.read_bytes()).hexdigest(), sums_before)

    def test_quota_evicts_clean_first_and_fails_closed_for_protected(self) -> None:
        now = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
        with Scratch() as tmp:
            store = DiagnosticRunStore(
                Path(tmp) / "runs",
                RunRetentionPolicy(pass_clean_mode=CLEAN_MODE_SUMMARY, max_total_bytes=1200),
            )
            store.record_run(doc_id="DOC-A", run_id="r1", outcome="clean", created_at=now - timedelta(hours=2))
            store.record_run(doc_id="DOC-B", run_id="r2", outcome="clean", created_at=now - timedelta(hours=1))
            store.record_run(doc_id="DOC-C", run_id="r3", outcome="clean", created_at=now)
            # Only the newest clean run(s) fit under quota.
            self.assertLessEqual(store.summary_stats()["total_bytes"], 1200)

            with self.assertRaisesRegex(ValueError, "run_store_quota_exceeded"):
                store.record_run(
                    doc_id="DOC-D",
                    run_id="r-big",
                    outcome="fail",
                    artifacts={"dump.bin": b"z" * 2048},
                    created_at=now,
                )

    def test_traversal_and_symlink_guards(self) -> None:
        with Scratch() as tmp:
            root = Path(tmp)
            runs_dir = root / "runs"
            store = DiagnosticRunStore(runs_dir)

            with self.assertRaises(ValueError):
                store.record_run(doc_id="../escape", run_id="r1", outcome="clean")
            with self.assertRaises(ValueError):
                store.record_run(doc_id="DOC-1", run_id="r1", outcome="fail", artifacts={"../evil": b"1"})
            with self.assertRaises(ValueError):
                store.record_run(doc_id="DOC-1", run_id="r1", outcome="fail", artifacts={"/etc/passwd": b"1"})
            with self.assertRaises(ValueError):
                store.record_run(doc_id="DOC-1", run_id="r1", outcome="fail", artifacts={"summary.json": b"{}"})

            real_dir = root / "real"
            real_dir.mkdir()
            link_dir = root / "runs-link"
            link_dir.symlink_to(real_dir)
            with self.assertRaisesRegex(ValueError, "symlink"):
                DiagnosticRunStore(link_dir)

    def test_compare_and_select_best_run_veto_priority(self) -> None:
        r_wrong = {"run_id": "wrong", "metrics": {"wrong_address": 1, "critical_mismatches": 0, "matched_blocks": 999}}
        r_crit = {"run_id": "crit", "metrics": {"wrong_address": 0, "critical_mismatches": 1, "topology_diffs": 0}}
        r_topo = {"run_id": "topo", "metrics": {"wrong_address": 0, "critical_mismatches": 0, "topology_diffs": 2}}
        r_miss = {
            "run_id": "miss",
            "metrics": {"wrong_address": 0, "critical_mismatches": 0, "topology_diffs": 0, "missing_blocks": 1},
        }
        r_best = {
            "run_id": "best",
            "metrics": {
                "wrong_address": 0,
                "critical_mismatches": 0,
                "topology_diffs": 0,
                "missing_blocks": 0,
                "native_gaps": 0,
                "matched_blocks": 50,
            },
        }

        cmp_res = compare_runs(r_wrong, r_crit)
        self.assertEqual(cmp_res["winner"], "crit")
        self.assertEqual(cmp_res["reason"], "wrong_address_veto")

        cmp_res2 = compare_runs(r_topo, r_miss)
        self.assertEqual(cmp_res2["winner"], "miss")
        self.assertEqual(cmp_res2["reason"], "topology_diffs")

        sel = select_best_run([r_wrong, r_crit, r_topo, r_miss, r_best])
        self.assertEqual(sel["status"], "selected")
        self.assertEqual(sel["selected"], "best")
        self.assertEqual(sel["vetoed"], ["wrong"])

        all_bad = select_best_run([r_wrong])
        self.assertEqual(all_bad["status"], "all_vetoed")
        self.assertIsNone(all_bad["selected"])

    def test_migration_016_invariants_and_immutable_history(self) -> None:
        sums_lines = [
            ln.strip() for ln in (ROOT / "migrations/pg19/SHA256SUMS").read_text(encoding="utf-8").splitlines() if ln
        ]
        # Migrations are append-only: 001..016 must stay listed, later ones may follow.
        self.assertGreaterEqual(len(sums_lines), 16)
        self.assertTrue(sums_lines[15].endswith("016_snapshot_lifecycle_gc.sql"))
        for line in sums_lines:
            expected, fname = line.split("  ", 1)
            actual = hashlib.sha256((ROOT / "migrations/pg19" / fname).read_bytes()).hexdigest()
            self.assertEqual(actual, expected, fname)

        sql = (ROOT / "migrations/pg19/016_snapshot_lifecycle_gc.sql").read_text(encoding="utf-8")
        # Plain SQL contract required by crates/pg/build.rs.
        for bad in ("\nBEGIN;\n", "\nCOMMIT;\n", "\nROLLBACK;\n"):
            self.assertNotIn(bad, sql)
        self.assertIn("DEFAULT 'keep'", sql)
        self.assertIn("p_dry_run boolean DEFAULT true", sql)
        self.assertIn("fs.gate_lock_global_shared()", sql)
        self.assertIn("fs.gate_lock_doc_exclusive(", sql)
        self.assertIn("fs.lib_head", sql)
        self.assertIn("s.pin_reason IS NULL", sql)
        self.assertIn("'gold_verified'", sql)
        self.assertIn("fs.pol_finding", sql)
        self.assertIn("fs.wrk_delivery", sql)
        self.assertIn("d.ack IS NULL", sql)
        self.assertIn("fs.rev_training_permission", sql)
        self.assertIn("fs.lib_audit", sql)
        self.assertIn("CREATE VIEW fs.v_storage_bloat_summary WITH (security_invoker = true)", sql)
        self.assertIn("OLD.manifest IS NULL OR NEW.manifest = OLD.manifest", sql)
        self.assertIn("OLD.inventory_proof IS NULL OR NEW.inventory_proof = OLD.inventory_proof", sql)

    def test_gc_requires_explicit_failed_scope_and_one_ordered_lock_path(self) -> None:
        directory = ROOT / "migrations/pg19"
        (migration,) = directory.glob("*_failed_snapshot_gc.sql")
        sql = " ".join(migration.read_text(encoding="utf-8").lower().split())
        self.assertIn("fs.compact_failed_snapshots(", sql)
        self.assertIn("fs.compact_superseded_snapshots(", sql)
        self.assertGreaterEqual(sql.count("p_dry_run boolean default true"), 2)
        self.assertIn("p_dry_run is not null", sql)
        self.assertIn("fs.lib_acquisition", sql)
        self.assertNotIn("gate_lock_doc_exclusive('gc'", sql)
        self.assertLess(sql.index("fs.gate_lock_global_exclusive()"), sql.index("fs.gate_lock_doc_exclusive("))
        self.assertIn("fs.wrk_delivery", sql)
        self.assertIn("fs.wrk_input", sql)
        self.assertIn("fs.lib_head", sql)
        self.assertIn("fs.rev_training_permission", sql)
        self.assertIn("fs.lib_audit", sql)
        self.assertIn("current_user = 'fs_owner'", sql)
        self.assertIn("set search_path = pg_catalog, fs, pg_temp", sql)

    def test_scale_telemetry_and_doctor_and_control_storage_endpoint(self) -> None:
        proj = estimate_scale_projection()
        self.assertEqual([t["documents"] for t in proj["tiers"]], [100_000, 500_000, 1_000_000])
        plan = build_monthly_partition_plan(months=3, start_year=2026, start_month=1, dry_run=True)
        self.assertTrue(plan["dry_run"])
        self.assertEqual(plan["partition_count"], 9)

        with Scratch() as tmp:
            root = Path(tmp)
            snaps_dir = root / "snapshots"
            unpacked_dir = root / "unpacked"
            unpacked_dir.mkdir()
            runs_dir = root / "runs"
            save_snapshot(
                snaps_dir,
                {
                    "schema": "reference-snapshot/1",
                    "snapshot_id": "DOC-S1",
                    "source_sha": "b" * 64,
                    "family_id": "fam_s1",
                    "cohort": "validation",
                    "status": "silver",
                    "provenance": {
                        "generator": "local-ocr/1",
                        "model": "tesseract-best",
                        "reviewer": None,
                        "human_verified": False,
                        "discrepancies": [],
                    },
                    "pages": [{"page": 1, "width_mpt": 595000.0, "height_mpt": 842000.0, "rotation": 0, "blocks": []}],
                },
                compressed=True,
                subdir="common",
                update_manifest=True,
            )
            DiagnosticRunStore(runs_dir).record_run(doc_id="DOC-S1", run_id="r1", outcome="clean")

            doc_rep = doctor.run_doctor(env_dir=root / "no-env", run_store_dir=runs_dir)
            self.assertIn("storage_telemetry", doc_rep)
            self.assertEqual(doc_rep["storage_telemetry"]["run_store"]["total_runs"], 1)
            self.assertEqual(doc_rep["storage_telemetry"]["retention_policy_default"], "keep")

            review_store = SnapshotArchiveReviewStore(snaps_dir, unpacked_dir)
            ctrl_store = ControlStore(
                review_store,
                template_tools_config=ROOT / "deploy/tools.example.json",
                runtime_tools_config=root / "runtime/tools-active.json",
                audit_report_path=root / "missing-audit.json",
                matrix_report_path=root / "missing-matrix.json",
                learning_workspace=root / "ws",
                run_store_dir=runs_dir,
            )
            srv = create_review_server(review_store, control=ctrl_store, host="127.0.0.1", port=0)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                url = f"http://127.0.0.1:{srv.server_port}/v1/control/storage"
                with urllib.request.urlopen(url, timeout=15) as resp:  # noqa: S310  # loopback test URL
                    self.assertEqual(resp.status, 200)
                    payload = json.loads(resp.read().decode("utf-8"))
                sub = {"$defs": CTRL_SCHEMA["$defs"], "$ref": "#/$defs/storage_view"}
                self.assertEqual(list(jsonschema.Draft202012Validator(sub).iter_errors(payload)), [])
                self.assertEqual(payload["run_store"]["total_runs"], 1)
                self.assertEqual(payload["retention_policy_default"], "keep")
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
