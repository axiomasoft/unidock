"""Public counters, including deliberately incomplete and conflicting synthetic outcomes."""

import json
import unittest

from tools.progress import report, unique

SCAN = "EST-PDF-SCAN-003"
MIX = "MIX-PDF-001"


def run(name="s1", scope="probe", **modes):
    return dict(run=name, scope=scope, modes=modes)


def scan(*states, **metrics):
    return dict(code=SCAN, accepted=True, targets=list(states) + ["missing"] * (13 - len(states)), **metrics)


class Progress(unittest.TestCase):
    def test_disabled(self):
        data = run(code=[dict(code=SCAN, analysis="disabled")])
        counts = report([data])["runs"]["s1"]["modes"]["code"]["totals"]["all"]
        self.assertEqual(counts["missing"], 13)
        with self.assertRaises(ValueError):
            report([run(code=[scan("value", analysis="disabled")])])

    def test_control(self):
        data = report([])["stage17"]
        self.assertEqual((data["common"]["inputs"], data["estimates"]["inputs"]), (20, 51))
        self.assertEqual((data["pdf"]["refused"], data["estimates/pdf"]["refused"]), (13, 10))
        for key, value in dict(
            inputs=71,
            accepted=53,
            complete=26,
            refused=18,
            fields=5647,
            items=35555,
            cells=589803,
            biff=64394,
            positions=510,
            missing=5647,
            false_confirmations=0,
            pair_precision=None,
        ).items():
            self.assertEqual(data["all"][key], value)

    def test_no_success_by_default(self):
        modes = report([run(ocr=[dict(code=SCAN), dict(code=MIX, accepted=False)])])["runs"]["s1"]
        self.assertEqual(modes["unavailable"]["gpu"], "not_measured")
        data = modes["modes"]["ocr"]
        self.assertNotIn("vs_stage17", data)
        counts = data["totals"]["all"]
        self.assertEqual((counts["inputs"], counts["unknown_receipt"], counts["refused"]), (2, 1, 1))
        self.assertEqual((counts["unknown"], counts["missing"], counts["fully_correct"]), (13, 0, 0))
        self.assertIsNone(counts["pair_precision"])
        self.assertIsNone(counts["usd_per_1000"])

    def test_orientation_is_not_accuracy(self):
        for pages in (11, 13):
            data = run(ocr=[dict(code=SCAN, orientation_known=9, pages=pages)])
            result = report([data])["runs"]["s1"]["modes"]["ocr"]
            self.assertEqual(result["totals"]["all"]["unknown"], 13)
            self.assertNotIn("orientation_errors", result["totals"]["all"])
            if pages == 13:
                self.assertEqual(result["vs_thumbnail"][SCAN]["net_known"], 9)
            else:
                self.assertFalse(result["vs_thumbnail"])

    def test_approval_and_address(self):
        all_pairs = ["pair"] * 13
        for pairs, false, complete, expected in (
            (all_pairs, 0, True, 1),
            (all_pairs, None, True, 0),
            (all_pairs, 1, True, 0),
            (all_pairs, 0, False, 0),
            (["value"] * 13, 0, True, 0),
        ):
            data = run(code=[scan(*pairs, complete=complete, false_confirmations=false)])
            totals = report([data])["runs"]["s1"]["modes"]["code"]["totals"]["all"]
            self.assertEqual(totals["fully_correct"], expected)

    def test_contributions(self):
        data = run(
            code=[scan("value", "wrong", "unknown")],
            prepared=[scan("pair", "pair", "unknown", "pair")],
            tuned=[scan("pair", "value", "pair", "pair", "pair")],
        )
        modes = report([data])["runs"]["s1"]["modes"]
        self.assertEqual(modes["code"]["totals"]["all"]["value_precision"], 0.5)
        self.assertEqual(modes["code"]["totals"]["all"]["pair_precision"], 0)
        self.assertEqual(modes["prepared"]["first_observed_pairs"], 3)
        self.assertEqual(modes["tuned"]["first_observed_pairs"], 2)
        delta = modes["tuned"]["vs_prepared"]
        self.assertEqual((delta["gained"], delta["lost"], delta["compared_fields"]), (1, 1, 12))

    def test_history_and_limits(self):
        data = [
            run(code=[scan("pair", words=1)]),
            run("s2", "package", code=[scan("wrong")]),
            run("s3", code=[scan("wrong"), dict(code=MIX)]),
            run("s4", code=[scan("value", words=3)]),
        ]
        runs = report(data)["runs"]
        self.assertNotIn("vs_previous", runs["s2"]["modes"]["code"])
        self.assertNotIn("vs_previous", runs["s3"]["modes"]["code"])
        self.assertEqual(runs["s2"]["modes"]["code"]["vs_stage17"]["net_accepted"], 1)
        change = runs["s4"]["modes"]["code"]["vs_previous"]
        self.assertEqual((change["run"], change["net_pairs"], change["net_words"]), ("s1", -1, 2))

    def test_cost_and_peaks(self):
        a = scan("pair", ram_bytes=2, external_calls=2, usd8=500000, training_examples=9)
        b = dict(code=MIX, accepted=False, ram_bytes=5, external_calls=0, training_examples=9)

        def totals():
            return report([run(code=[a, b])])["runs"]["s1"]["modes"]["code"]["totals"]["all"]

        self.assertIsNone(totals()["usd_per_1000"])
        b["usd8"] = 0
        self.assertEqual(totals()["usd_per_1000"], 2.5)
        self.assertEqual(totals()["external_fraction"], 0.5)
        self.assertEqual(totals()["ram_bytes"], 5)
        self.assertEqual(totals()["training_examples"], 9)

    def test_reject(self):
        for row in (
            dict(code="TEST"),
            dict(code=SCAN, targets=["pair"]),
            scan("extra"),
            scan(words=True),
            scan(tokens=-1),
            scan(cpu_s=float("nan")),
            scan(text="data"),
            dict(scan("pair"), accepted=False),
            dict(code=MIX, complete=True),
        ):
            with self.assertRaises(ValueError):
                report([run(ocr=[row])])
        for data in ([run(ocr=[scan(), scan()])], [run(code=[scan()], ocr=[dict(code=MIX)])], [run(code=[scan()])] * 2):
            with self.assertRaises(ValueError):
                report(data)
        with self.assertRaises(ValueError):
            json.loads('{"s": 1, "s": 2}', object_pairs_hook=unique)
