"""Unit tests for turnkey tools/eval/acceptance.py subcommands."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from ops.scratch import Scratch
from tools.eval import acceptance
from tools.eval.snapshots import filter_approved_gold, load_archive, save_snapshot

ROOT = Path(__file__).resolve().parents[2]


def _make_manifest() -> dict:
    protocol = json.loads((ROOT / "schemas/eval/v1/protocol.json").read_text(encoding="utf-8"))
    sources = []
    idx = 0
    for stratum, count in sorted(protocol["strata"].items()):
        for _ in range(count):
            idx += 1
            sources.append(
                {
                    "sha": f"{idx:064x}",
                    "family_id": f"fam_{idx:03d}",
                    "template": f"tpl_{idx:03d}",
                    "stratum": stratum,
                    "cohort": "holdout",
                }
            )
    return {"sources": sources}


def _make_records(diff: float = 0.05, status: str = "ok") -> list[dict]:
    protocol = json.loads((ROOT / "schemas/eval/v1/protocol.json").read_text(encoding="utf-8"))
    recs = []
    idx = 0
    for stratum, count in sorted(protocol["strata"].items()):
        for _ in range(count):
            idx += 1
            recs.append(
                {
                    "family_id": f"fam_{idx:03d}",
                    "stratum": stratum,
                    "status": status,
                    "identity_verified": True,
                    "critical_false_confirmations": 0,
                    "diff": diff,
                    "gold_seq": ["a", "b", "c"],
                    "pred_seq": ["a", "b", "c"],
                }
            )
    return recs


class D15CliTests(unittest.TestCase):
    def test_validate_manifest_ok_and_overlap_rejected(self) -> None:
        with Scratch() as tmp:
            root = Path(tmp)
            m_path = root / "manifest.json"
            k_path = root / "known.json"
            manifest = _make_manifest()
            m_path.write_text(json.dumps(manifest), encoding="utf-8")
            k_path.write_text(json.dumps(["f" * 64]), encoding="utf-8")
            res = acceptance.cmd_validate_manifest(m_path, k_path)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["total_sources"], 60)

            k_path.write_text(json.dumps([manifest["sources"][0]["sha"]]), encoding="utf-8")
            bad = acceptance.cmd_validate_manifest(m_path, k_path)
            self.assertFalse(bad["ok"])
            self.assertTrue(any("overlap_with_known_sha" in e for e in bad["errors"]))

    def test_check_annotations_and_promote_archive(self) -> None:
        with Scratch() as tmp:
            root = Path(tmp)
            r_path = root / "ratings.json"
            a = [f"c{i % 5}" for i in range(60)]
            b = list(a)
            b[4] = "c4"
            r_path.write_text(json.dumps({"matrix": [a, b]}), encoding="utf-8")
            ann = acceptance.cmd_check_annotations(r_path, n_boot=300)
            self.assertTrue(ann["ok"], ann)

            silver_dir = root / "silver"
            gold_dir = root / "gold"
            save_snapshot(
                silver_dir,
                {
                    "schema": "reference-snapshot/1",
                    "snapshot_id": "s1",
                    "source_sha": "a" * 64,
                    "family_id": "fam_a",
                    "cohort": "holdout",
                    "status": "silver",
                    "provenance": {"generator": "test", "model": "m", "discrepancies": []},
                    "pages": [
                        {
                            "page": 1,
                            "width_mpt": 100,
                            "height_mpt": 100,
                            "blocks": [
                                {
                                    "block_id": "b1",
                                    "role": "paragraph",
                                    "bbox": [0, 0, 50, 50],
                                    "text": "10",
                                    "visibility": "visible",
                                    "criticality": "normal",
                                    "numeric_checks": [{"kind": "sum", "terms": ["4", "6"], "total": "10"}],
                                }
                            ],
                        }
                    ],
                },
            )
            prom = acceptance.cmd_promote_archive(silver_dir, gold_dir)
            self.assertTrue(prom["ok"], prom)
            self.assertEqual(prom["gold_verified"], 0)
            self.assertEqual(prom["silver"], 1)
            self.assertEqual(filter_approved_gold(load_archive(gold_dir)), [])

    def test_evaluate_gates_pass_and_fail_closed(self) -> None:
        with Scratch() as tmp:
            root = Path(tmp)
            a = [f"c{i % 5}" for i in range(60)]
            b = list(a)
            b[9] = "c4"
            r_path = root / "ratings.json"
            r_path.write_text(json.dumps({"matrix": [a, b]}), encoding="utf-8")

            ok_path = root / "records_ok.json"
            ok_path.write_text(json.dumps(_make_records(diff=0.05, status="ok")), encoding="utf-8")
            verdict_ok = acceptance.cmd_evaluate_gates(ok_path, r_path)
            self.assertTrue(verdict_ok["admitted"], verdict_ok)

            bad_recs = _make_records(diff=0.0, status="unknown")
            bad_recs[0]["critical_false_confirmations"] = 1
            bad_recs[1]["identity_verified"] = False
            bad_path = root / "records_bad.json"
            bad_path.write_text(json.dumps(bad_recs), encoding="utf-8")
            verdict_bad = acceptance.cmd_evaluate_gates(bad_path, r_path)
            self.assertFalse(verdict_bad["admitted"])
            self.assertTrue(any("open_or_invalid_slots" in s for s in verdict_bad["stops"]))
            self.assertTrue(any("critical_false_confirmations" in s for s in verdict_bad["stops"]))
            self.assertTrue(any("unverified_identity" in s for s in verdict_bad["stops"]))

    def test_nw_f1_is_diagnostic_not_blocking(self) -> None:
        with Scratch() as tmp:
            root = Path(tmp)
            a = [f"c{i % 5}" for i in range(60)]
            b = list(a)
            b[9] = "c4"
            r_path = root / "ratings.json"
            r_path.write_text(json.dumps({"matrix": [a, b]}), encoding="utf-8")

            recs = _make_records(diff=0.05, status="ok")
            for r in recs:
                r["gold_seq"] = ["a", "b", "c", "d"]
                r["pred_seq"] = ["z"]  # Deliberately very low NW F1
            p_path = root / "records_low_nw.json"
            p_path.write_text(json.dumps(recs), encoding="utf-8")
            verdict = acceptance.cmd_evaluate_gates(p_path, r_path, run_mutations=True, run_meta_eval=True)
            self.assertTrue(verdict["admitted"], verdict)
            self.assertFalse(verdict["diagnostics"]["nw_f1_blocking"])
            self.assertFalse(any("aligned_f1" in s for s in verdict["stops"]))
            self.assertEqual(verdict["mutation_gate"]["score_label"], "10/10")
            self.assertTrue(verdict["comparator_meta_eval"]["passed"])


if __name__ == "__main__":
    unittest.main()
