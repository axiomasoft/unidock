"""Checks for read-only real-document evaluation of synthetic-trained LSTM."""
import json
from pathlib import Path
import unittest


REPORT = Path(__file__).resolve().parents[2] / "target/reports/learning-real-eval.json"


class LearningRealEval(unittest.TestCase):
    def test_report_invariants(self):
        if not REPORT.is_file():
            self.skipTest("no local report artifact in target/reports/learning-real-eval.json")
        data = json.loads(REPORT.read_bytes())
        self.assertEqual(data["protocol"], "learning-real-eval/1")
        self.assertEqual(data["training_source"], "synthetic_cells_18_2_only")
        self.assertEqual(data["training_rows"], 192)
        self.assertEqual(data["real_docs_in_training"], 0)
        self.assertEqual(data["revoked_models_used"], 0)
        self.assertNotEqual(data["tuned_sha"], data["base_sha"])
        self.assertEqual(set(data["profiles"]), {"best", "e05", "tuned", "tuned_int"})
        for name, p in data["profiles"].items():
            self.assertEqual(p["synth_cells"]["assigned"], 96, name)
            self.assertEqual(p["synth_legacy"]["assigned"], 48, name)
            self.assertEqual(p["exp2"]["total"], 10, name)
            self.assertEqual(p["junction"]["positive"], 18, name)
            self.assertEqual(p["junction"]["negative"], 6, name)
        # Ensure zero raw corpus estimate strings leaked into the public report.
        text = REPORT.read_text()
        for forbidden in ("186,68", "1 033,360", "13 247,35", "67 562,97", "3 326,43"):
            self.assertNotIn(forbidden, text)
        self.assertEqual(data["decision"]["active_profile"], "best")
        self.assertIn(data["decision"]["promotion"], ("keep_best_until_d15", "candidate_needs_d15"))
