"""Small adversarial controls independent of the trial simulator."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from tests.integration.evaluation import align, score
from tools.eval.study import ROOT, collect, plan

from .matrix import fixtures, routes


class Controls(unittest.TestCase):
    def setUp(self):
        self.inventory, self.packets, gold = fixtures()
        self.source = self.inventory[1]["sha"]
        self.rows = gold[self.source]

    def evaluate(self, expected, actual, version="literal/1"):
        return score(
            dict(slot="mask", source=self.source, status="ok", answer=actual),
            expected,
            version,
        )[0]

    def test_denominators(self):
        self.assertTrue(self.evaluate([], [])["exact"])
        self.assertEqual(self.evaluate([], self.rows)["fp"], 2)
        self.assertEqual(self.evaluate(self.rows, [])["fn"], 2)
        missing = self.evaluate(None, self.rows)
        self.assertTrue(missing["mask"])
        self.assertEqual(missing["fp"], 0)
        for state in ("unknown", "illegible"):
            self.assertEqual(
                self.evaluate([dict(self.rows[0], state=state)], [])["fn"], 0
            )
        row = self.rows[0]
        self.assertEqual(self.evaluate([row], [row, row])["fp"], 1)
        self.assertEqual(align([row, row], [row]), (1, True))
        self.assertFalse(self.evaluate(self.rows, self.rows[::-1])["exact"])

    def test_decimals_and_address(self):
        a, b = self.rows
        swapped = [
            dict(r, value=t["value"], confirmed=True) for r, t in ((a, b), (b, a))
        ]
        verdict = self.evaluate(self.rows, swapped)
        self.assertEqual(
            [verdict[k] for k in ("tp", "fp", "fn", "critical")], [0, 2, 2, 2]
        )
        for change in (
            dict(value=1),
            dict(value="NaN"),
            dict(value="1.0000000000000001"),
            dict(unit="кг"),
            dict(name="Maтериал"),
            dict(state="absent", value=None),
            dict(geometry=[1, 0, 2, 1]),
            dict(address="B1"),
            dict(source="foreign"),
            dict(formula="SUM(A1)"),
            dict(basis=[]),
            dict(scale="1000"),
        ):
            self.assertEqual(
                self.evaluate([a], [dict(a, confirmed=True, **change)])["critical"], 1
            )
        alternate = dict(a, value="1,00", lexeme="1,00")
        self.assertFalse(self.evaluate([a], [alternate])["exact"])
        self.assertTrue(self.evaluate([a], [alternate], "decimal/1")["exact"])

    def test_interrupted_slot(self):
        hits = []

        def stop(key, packet, route):
            hits.append(key)
            raise TimeoutError

        with TemporaryDirectory(dir=ROOT / "target") as path:
            manifest = plan(self.inventory, list(routes()), set())
            with self.assertRaises(TimeoutError):
                collect(Path(path), manifest, self.packets, stop)
            with self.assertRaisesRegex(ValueError, "pending slot"):
                collect(Path(path), manifest, self.packets, stop)
            self.assertEqual(len(hits), 1)
            self.inventory[0]["cohort"] = "evaluation"
            with self.assertRaisesRegex(ValueError, "closed"):
                collect(Path(path), manifest, self.packets, stop)
            self.assertEqual(len(hits), 1)


if __name__ == "__main__":
    unittest.main()
