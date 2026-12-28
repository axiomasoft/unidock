"""Unit tests for the neutral /v1/control/* endpoints and ControlStore fail-closed invariants."""

from __future__ import annotations

import hashlib
import json
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import jsonschema

from adapters.host.review import ControlStore, SnapshotArchiveReviewStore, create_review_server
from ops.scratch import Scratch
from tools.eval.snapshots import save_snapshot

ROOT = Path(__file__).resolve().parents[2]
CTRL_SCHEMA = json.loads((ROOT / "schemas/host/v1/control-api.json").read_text(encoding="utf-8"))
TOOLS_TEMPLATE = ROOT / "deploy/tools.example.json"


def _assert_matches_def(tc: unittest.TestCase, def_name: str, payload: dict) -> None:
    sub = {"$defs": CTRL_SCHEMA["$defs"], "$ref": f"#/$defs/{def_name}"}
    errs = list(jsonschema.Draft202012Validator(sub).iter_errors(payload))
    tc.assertEqual(errs, [], f"{def_name} validation errors: {errs}")


def _sample_snap(doc_id: str, family_id: str) -> dict:
    return {
        "schema": "reference-snapshot/1",
        "snapshot_id": doc_id,
        "source_sha": "a" * 64,
        "family_id": family_id,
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
    }


def _http_json(url: str, *, method: str = "GET", body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)  # noqa: S310  # loopback test URL
    try:
        with urllib.request.urlopen(req, timeout=20) as r:  # noqa: S310  # loopback test URL
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class ControlApiTests(unittest.TestCase):
    def test_control_endpoints_schema_and_fail_closed_guards(self) -> None:
        template_sha_before = hashlib.sha256(TOOLS_TEMPLATE.read_bytes()).hexdigest()
        with Scratch() as tmp:
            root = Path(tmp)
            snaps_dir = root / "snapshots"
            unpacked_dir = root / "unpacked"
            unpacked_dir.mkdir(parents=True)
            save_snapshot(
                snaps_dir, _sample_snap("DOC-1", "fam_1"), compressed=True, subdir="common", update_manifest=True
            )

            audit_path = root / "audit.json"
            audit_path.write_text(
                json.dumps(
                    {
                        "total": 2,
                        "passed": 1,
                        "failed": 1,
                        "by_format": {
                            "txt": {
                                "total": 1,
                                "passed": 1,
                                "failed": 0,
                                "missing_blocks": 0,
                                "critical_mismatches": 0,
                                "topology_diffs": 0,
                                "native_gaps": 0,
                            },
                            "pdf": {
                                "total": 1,
                                "passed": 0,
                                "failed": 1,
                                "missing_blocks": 5,
                                "critical_mismatches": 1,
                                "topology_diffs": 0,
                                "native_gaps": 2,
                            },
                        },
                        "rows": [
                            {
                                "code": "DOC-1",
                                "format": "txt",
                                "ref_status": "silver",
                                "passed": True,
                                "matched": 1,
                                "missing_blocks": 0,
                                "extra_blocks": 0,
                                "critical_mismatches": 0,
                                "topology_diffs": 0,
                                "native_gaps": [],
                                "diagnostics": {"page_set_iou": 1.0, "cdm": 1.0},
                            },
                            {
                                "code": "DOC-2",
                                "format": "pdf",
                                "ref_status": "silver",
                                "passed": False,
                                "matched": 0,
                                "missing_blocks": 5,
                                "extra_blocks": 2,
                                "critical_mismatches": 1,
                                "topology_diffs": 0,
                                "native_gaps": ["gap:test"],
                                "diagnostics": {"page_set_iou": 0.4, "cdm": 0.0},
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )
            runtime_cfg = root / "runtime/tools-active.json"
            matrix_out = root / "reports/ocr-matrix.json"
            ws_dir = root / "learning_ws"
            ws_dir.mkdir()
            (ws_dir / "state.json").write_text(
                json.dumps({"v": 1, "catalog_epoch": 3, "catalog": {"m1": {}}}), encoding="utf-8"
            )

            review_store = SnapshotArchiveReviewStore(snaps_dir, unpacked_dir)
            control_store = ControlStore(
                review_store,
                template_tools_config=TOOLS_TEMPLATE,
                runtime_tools_config=runtime_cfg,
                audit_report_path=audit_path,
                matrix_report_path=matrix_out,
                learning_workspace=ws_dir,
            )
            srv = create_review_server(review_store, control=control_store, host="127.0.0.1", port=0)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                base = f"http://127.0.0.1:{srv.server_port}"

                # Audit
                code, audit = _http_json(f"{base}/v1/control/audit")
                self.assertEqual(code, 200)
                _assert_matches_def(self, "audit_summary", audit)
                self.assertTrue(audit["available"])
                self.assertEqual(audit["rows"][1]["page_set_iou"], 0.4)

                # Providers (reads template, all fail-closed)
                code, prov = _http_json(f"{base}/v1/control/providers")
                self.assertEqual(code, 200)
                _assert_matches_def(self, "providers_view", prov)
                self.assertFalse(prov["is_runtime_override"])
                self.assertFalse(prov["agent_grant"])
                self.assertFalse(prov["physical_deletion_enabled"])

                # Missing actor rejected 400
                code, _ = _http_json(
                    f"{base}/v1/control/providers/profiles/codex-tera",
                    method="POST",
                    body={"actor": " ", "enabled": True},
                )
                self.assertEqual(code, 400)

                # Unknown profile rejected 404
                code, _ = _http_json(
                    f"{base}/v1/control/providers/profiles/no-such",
                    method="POST",
                    body={"actor": "alice", "enabled": True},
                )
                self.assertEqual(code, 404)

                # Physical deletion locked off (400)
                code, _ = _http_json(
                    f"{base}/v1/control/providers/settings",
                    method="POST",
                    body={"actor": "alice", "physical_deletion_enabled": True},
                )
                self.assertEqual(code, 400)

                # Enable codex-tera & agent_grant in runtime override (template stays untouched)
                code, prov2 = _http_json(
                    f"{base}/v1/control/providers/profiles/codex-tera",
                    method="POST",
                    body={"actor": "alice", "enabled": True},
                )
                self.assertEqual(code, 200)
                _assert_matches_def(self, "providers_view", prov2)
                self.assertTrue(prov2["is_runtime_override"])
                self.assertTrue(next(p for p in prov2["profiles"] if p["profile_id"] == "codex-tera")["enabled"])

                code, prov3 = _http_json(
                    f"{base}/v1/control/providers/settings", method="POST", body={"actor": "alice", "agent_grant": True}
                )
                self.assertEqual(code, 200)
                self.assertTrue(prov3["agent_grant"])

                # Benchmark matrix dry-run writes report and matches schema
                code, mat = _http_json(
                    f"{base}/v1/control/benchmarks/matrix/run", method="POST", body={"actor": "alice", "dry_run": True}
                )
                self.assertEqual(code, 200)
                _assert_matches_def(self, "benchmark_matrix_view", mat)
                self.assertFalse(mat["formal_eval_ready"])
                self.assertTrue(matrix_out.is_file())

                # Non-dry-run benchmark blocked with 0 approved gold
                code, _ = _http_json(
                    f"{base}/v1/control/benchmarks/matrix/run", method="POST", body={"actor": "alice", "dry_run": False}
                )
                self.assertEqual(code, 400)

                # Training status reports cohort isolation & blocked readiness
                code, tr = _http_json(f"{base}/v1/control/training/status")
                self.assertEqual(code, 200)
                _assert_matches_def(self, "training_status_view", tr)
                self.assertEqual(tr["fixed_fallback_ocr"], "tesseract-best")
                self.assertEqual(tr["training_eligible_gold"], 0)
                self.assertEqual(tr["catalog_epoch"], 3)
                self.assertEqual(tr["registered_models"], 1)
                self.assertTrue(all(not b["ready"] for b in tr["branches"]))
            finally:
                srv.shutdown()
                srv.server_close()
                th.join(timeout=5)

        self.assertEqual(hashlib.sha256(TOOLS_TEMPLATE.read_bytes()).hexdigest(), template_sha_before)


if __name__ == "__main__":
    unittest.main()
