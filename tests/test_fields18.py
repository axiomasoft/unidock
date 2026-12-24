from decimal import Decimal
import unittest

from adapters.host.tables import decimal, key, Table, Reading
from benchmarks.fields18 import SSR, score
from tools.progress import report


class Tables(unittest.TestCase):
    def test_numeric(self):
        self.assertEqual(key("1 987,61"), key("1\u00a0987.61"))
        self.assertEqual(decimal("−73,15"), Decimal("-73.15"))
        self.assertNotEqual(key("−73,15"), key("73,15"))
        for bad in ("12,345", "1.021", "2,76,", "7 01,56", "4,1.3", "100 руб.", ""):
            self.assertIsNone(decimal(bad))

    def test_duplicate_value_in_wrong_column(self):
        # Same row and same number. Only the last column carries the total.
        def amount(x):
            obs = {
                "pdf_mpt": [
                    [x, y] for x, y in [(x, 495000), (x + 1000, 495000), (x + 1000, 499000), (x, 499000)]
                ]
            }
            words = (dict(value=dict(observation=obs)),)
            return Reading({"ref": "point"}, "prepared", "21,50", words, False)

        for x, want in [(820000, "value"), (1360000, "pair")]:
            outcomes, counters, _ = score(SSR, ["", "", "", "21.50"], {"amount1": (1, amount(x))})
            self.assertEqual(outcomes[3], want)
            self.assertEqual(counters["address_correct"], want == "pair")

    def test_mixed_version(self):
        def row(n, version):
            return dict(
                address=dict(
                    rev="rev",
                    snap="snap",
                    space="space",
                    part="ocr1",
                    ref=f"ocr1-row{n}",
                    selector=dict(kind="record", path=[str(n)]),
                ),
                value=dict(
                    source_sha="src", method=version, v=1, row=n, page=1, observation=dict(kind="region")
                ),
            )

        with self.assertRaises(ValueError):
            Table([row(1, "a"), row(2, "b")])

    def test_missing_address(self):
        with self.assertRaises(ValueError):
            report(
                [
                    dict(
                        run="bad",
                        scope="probe",
                        modes={
                            "retry": [
                                dict(
                                    code=SSR,
                                    targets=["pair"] + ["missing"] * 10,
                                    address_correct=0,
                                    address_wrong=1,
                                )
                            ]
                        },
                    )
                ]
            )


class SavedTrial(unittest.TestCase):
    def test_trial(self):
        import hashlib
        import json
        from pathlib import Path
        from tools.progress import report, unique
        from benchmarks.fields18 import COM, SCAN

        def load(name):
            return json.loads(Path("reports/18", name + ".json").read_bytes(), object_pairs_hook=unique)

        run, info = load("fields18"), load("layer18")
        self.assertEqual(
            info["method"], hashlib.sha256(Path("adapters/ocr/method.lock").read_bytes()).hexdigest()
        )
        self.assertEqual(info["visual"], "provisional")
        docs = info["documents"]
        self.assertEqual(len(docs), 13)
        self.assertEqual(sum(d["records"]["region"] for d in docs.values()), 34)
        self.assertEqual(sum(d["controls"] for d in docs.values()), 36)
        self.assertTrue(all(not d["proposals"]["retry"] for k, d in docs.items()
                            if k.startswith(("NEG-", "CONT-", "DRAW-", "MIX-"))))
        self.assertEqual(docs[SSR]["arithmetic"]["retry"], "consistent")
        self.assertEqual(docs[COM]["arithmetic"]["retry"]["grand"], "consistent")
        self.assertEqual(docs[COM]["arithmetic"]["retry"]["status"], "partial")
        totals = report([run])["runs"][run["run"]]["modes"]
        for mode, expected in [("ocr", 2), ("prepared", 26), ("combined", 27), ("retry", 30)]:
            data = totals[mode]["totals"]["all"]
            self.assertEqual(data["fields"], 109)
            self.assertEqual(data["pair"], expected)
            self.assertEqual(data["address_wrong"], 0)
            for row in run["modes"][mode]:
                hits = docs[row["code"]][mode]
                self.assertEqual(
                    [x["target"] for x in hits], [i for i, s in enumerate(row["targets"]) if s == "pair"]
                )
        self.assertEqual(totals["retry"]["vs_combined"]["lost"], 0)
        self.assertEqual(totals["retry"]["vs_combined"]["gained"], 3)
        self.assertEqual(totals["retry"]["vs_prepared"]["lost"], 0)
        self.assertEqual(totals["retry"]["vs_prepared"]["gained"], 4)
        self.assertEqual(totals["retry"]["totals"]["all"]["missing"], 74)
        control = docs[SCAN]["junction"]
        self.assertEqual(control["prepared"]["pair"], 16)
        self.assertEqual(control["retry"]["pair"], 18)
        self.assertEqual(control["retry"]["negative_proposals"], 0)
