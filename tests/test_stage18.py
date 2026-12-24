"""Reconcile published counters without raw pages, originals, models or Docker."""
from collections import Counter
import json
from pathlib import Path
import unittest

from tools.progress import report, unique

ROOT = Path(__file__).resolve().parents[1]/"reports/18"


def load(name):
    return json.loads((ROOT/(name+".json")).read_bytes(), object_pairs_hook=unique)


class Stage18(unittest.TestCase):
    def test_scoped_evidence(self):
        names = ["pool16", "pool32", "gsfx17", "gsfx18", "pdf-scan", "pdf-rest"]
        runs = report(load(name) for name in names)["runs"]
        self.assertEqual(len(runs), len(names))
        for name, count in (("pool16", 12), ("pool32", 13)):
            totals = runs[name]["modes"]["code"]["totals"]
            self.assertEqual(totals["all"]["inputs"], 71)
            self.assertEqual(totals["all"]["missing"], 5647)
            self.assertEqual(totals["pdf"]["accepted"], count)
            self.assertEqual(totals["pdf"]["complete"], 0)
        gsfx = runs["gsfx18"]["modes"]["code"]
        measured = load("agelto-d18")["totals"]
        self.assertEqual(gsfx["vs_previous"]["net_values"],
                         measured["quantity_matches"]+measured["header_matches"])
        self.assertEqual(gsfx["totals"]["all"]["missing"], measured["unmatched"])
        self.assertEqual(gsfx["totals"]["all"]["pair"], 0)
        diagnostics = load("observations")
        for group in ("pdf18_scan", "pdf18_rest"):
            for mode in ("ocr", "prepared"):
                for code, stats in runs[group]["modes"][mode]["documents"].items():
                    angles = Counter(diagnostics[code][mode]["rotations"])
                    angles.pop("None", None)
                    self.assertEqual(stats["orientation_known"], angles.total())
                    self.assertEqual(stats["pair"], 0)
        self.assertEqual(len(diagnostics), 13)
        self.assertEqual([p["page"] for p in load("tables")["pages"]], list(range(1,14)))
