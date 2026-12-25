"""Small checks for signed-18 without invoking training or using document inputs."""

import json
import unittest
from pathlib import Path

from adapters.wire import sha
from ops.scratch import Scratch

from .cycle import HERE, ROOT, Ledger, compare, error, render


class CycleTests(unittest.TestCase):
    def test_strict_error_classes(self):
        for reading, reason in [
            ("-0,8 м", "exact"),
            ("0,8 м", "sign"),
            ("-0.8 м", "comma"),
            ("-,8 м", "zero"),
            ("-0,8", "unit"),
            ("-0,8м", "spacing"),
            ("-0,9 м", "other"),
            (None, "missing"),
        ]:
            self.assertEqual(error("-0,8 м", reading), reason)

    def test_paired_score_includes_gaps_and_losses(self):
        result = compare(
            {"a": "5", "b": "6", "c": "9"}, {"a": "5", "c": "8"}, {"b": "6"}
        )
        self.assertEqual(result["assigned"], 3)
        self.assertEqual(result["errors"], {"exact": 1, "other": 1, "missing": 1})
        self.assertEqual((result["gained"], result["lost"], result["delta"]), (1, 1, 0))
        self.assertEqual(result["confirmed"], 0)

    def test_collection_and_withdrawal(self):
        with Scratch() as tmp:
            root = Path(tmp)
            store = Ledger(root)
            a, b, *_ = render("train", 1)
            probe = next(render("probe", 0))
            store.collect(probe, None, None)
            self.assertFalse(store.records)
            for row in (a, b):
                self.assertTrue(store.collect(row, None, "control"))
                self.assertFalse(store.collect(row, None, "control"))
            with self.assertRaisesRegex(ValueError, "conflict"):
                store.collect({**a, "truth": "changed"}, None, "control")
            with self.assertRaisesRegex(ValueError, "overlap"):
                store.collect({**b, "split": "probe"}, None, "control")
            first, rows, skipped = store.snapshot(root)
            self.assertEqual(len(rows), 2)
            self.assertFalse(skipped)
            self.assertEqual(store.snapshot(root)[0], first)
            grant = rows[0]["grant"]
            store.journal.append("grant.revoked", grant, store.permissions[grant])
            with self.assertRaisesRegex(ValueError, "expired or revoked"):
                store.authority.open(first)
            second, rows, skipped = store.snapshot(root)
            self.assertNotEqual(first, second)
            self.assertEqual(len(rows), 1)
            self.assertNotEqual(rows[0]["grant"], grant)
            self.assertEqual(skipped, {"expired or revoked": 1})

    def test_report(self):
        report_path = ROOT / "target/reports/learning.json"
        if not report_path.is_file():
            self.skipTest("no local report artifact in target/reports/learning.json")
        report = json.loads(report_path.read_bytes())
        self.assertFalse(report["release"])
        self.assertTrue(report["synthetic"])
        for name, digest in report["training"].items():
            self.assertEqual(sha((HERE / name).read_bytes()), digest)
        self.assertEqual(report["families"], {"train": 3, "probe": 2})
        self.assertEqual(report["rollback"], "best")
        self.assertEqual(
            report["withdrawal"]["blocked"], ["candidate-1", "candidate-2"]
        )
        self.assertEqual(report["withdrawal"]["rows"], 191)
        for size, data in zip([96, 192], report["datasets"], strict=True):
            self.assertEqual(data["rows"], size)
            self.assertEqual(sum(data["observations"].values()), size)
            self.assertNotEqual(data["weights"], report["parent"])
        results = report["results"]
        self.assertEqual(
            set(results),
            {"best", "e05", "paddle", "contrast", "candidate-1", "candidate-2"},
        )
        for tag, result in results.items():
            previous = "candidate-1" if tag == "candidate-2" else "best"
            self.assertEqual(result["assigned"], 48)
            self.assertEqual(sum(result["errors"].values()), 48)
            self.assertEqual(result["confirmed"], 0)
            self.assertEqual(result["delta"], result["gained"] - result["lost"])
            self.assertEqual(
                result["delta"],
                result["errors"]["exact"] - results[previous]["errors"]["exact"],
            )
            if tag.startswith("candidate-"):
                self.assertEqual(
                    result["delta_best"],
                    result["errors"]["exact"] - results["best"]["errors"]["exact"],
                )
