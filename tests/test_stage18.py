"""Reconcile published stage 18 counters and invariants without raw pages, originals, models or Docker."""
from collections import Counter
import hashlib
import json
from pathlib import Path
import unittest

from tools.progress import report, unique

ROOT = Path(__file__).resolve().parents[1] / "reports/18"


def load(name):
    return json.loads((ROOT / (name + ".json")).read_bytes(), object_pairs_hook=unique)


class Stage18(unittest.TestCase):
    def test_scoped_evidence(self):
        names = [
            "pool16",
            "defer16",
            "pool32",
            "gsfx17",
            "gsfx18",
            "gsfx18-native",
            "gsfx18-legacy",
            "workbook18-progress",
            "docx18-progress",
            "pdf-scan",
            "pdf-rest",
            "fields18",
        ]
        runs = report(load(name) for name in names)["runs"]
        self.assertEqual(len(runs), len(names))
        for name, count, complete in (("pool16", 12, 17), ("defer16", 11, 26), ("pool32", 13, 26)):
            totals = runs[name]["modes"]["code"]["totals"]
            self.assertEqual(totals["all"]["inputs"], 71)
            self.assertEqual(totals["all"]["missing"], 5647)
            self.assertEqual(totals["all"]["complete"], complete)
            self.assertEqual(totals["pdf"]["accepted"], count)
            self.assertEqual(totals["pdf"]["complete"], 0)
        self.assertEqual(runs["defer16"]["modes"]["code"]["totals"]["all"]["accepted"], 64)
        self.assertEqual(runs["pool32"]["modes"]["code"]["totals"]["all"]["accepted"], 66)

        gsfx = runs["gsfx18"]["modes"]["code"]
        measured = load("agelto-d18")["totals"]
        self.assertEqual(gsfx["vs_previous"]["net_values"],
                         measured["quantity_matches"] + measured["header_matches"])
        self.assertEqual(gsfx["totals"]["all"]["missing"], measured["unmatched"])
        self.assertEqual(gsfx["totals"]["all"]["pair"], 0)
        amounts = load("agelto-gsfx-amounts")
        self.assertEqual(runs["gsfx18_legacy"]["modes"]["code"]["totals"]["all"]["value"], 2518)
        self.assertEqual(runs["gsfx18_native"]["modes"]["code"]["totals"]["all"]["value"], 2443)
        self.assertEqual(amounts["confirmed"], 0)
        self.assertEqual(amounts["totals"]["legacy_value"], 2518)
        self.assertEqual(amounts["totals"]["native_value"], 2443)

        wb = runs["sheet18"]["modes"]["code"]["totals"]["all"]
        self.assertEqual((wb["inputs"], wb["value"], wb["wrong"], wb["missing"], wb["pair"]),
                         (7, 1505, 53, 518, 0))
        dx = runs["docx18"]["modes"]["code"]["totals"]["all"]
        self.assertEqual((dx["inputs"], dx["value"], dx["wrong"], dx["missing"], dx["pair"]),
                         (6, 12, 0, 0, 0))

        diagnostics = load("observations")
        for group in ("pdf18_scan", "pdf18_rest"):
            for mode in ("ocr", "prepared"):
                for code, stats in runs[group]["modes"][mode]["documents"].items():
                    angles = Counter(diagnostics[code][mode]["rotations"])
                    angles.pop("None", None)
                    self.assertEqual(stats["orientation_known"], angles.total())
                    self.assertEqual(stats["pair"], 0)
        self.assertEqual(len(diagnostics), 13)
        self.assertEqual([p["page"] for p in load("tables")["pages"]], list(range(1, 14)))

        fields = runs["ocr18_layer"]["modes"]
        for mode, pairs in (("ocr", 2), ("prepared", 26), ("combined", 27), ("retry", 30)):
            all_t = fields[mode]["totals"]["all"]
            self.assertEqual((all_t["fields"], all_t["pair"], all_t["address_wrong"]), (109, pairs, 0))
        self.assertEqual(fields["retry"]["vs_combined"]["lost"], 0)

        layer = load("layer18")
        self.assertEqual(
            layer["method"], hashlib.sha256(Path("adapters/ocr/method.lock").read_bytes()).hexdigest()
        )
        self.assertEqual(layer["documents"]["EST-PDF-SCAN-003"]["junction"]["retry"]["pair"], 18)
        self.assertEqual(layer["documents"]["EST-PDF-SCAN-003"]["junction"]["retry"]["negative_proposals"], 0)

        ruled = load("ruled-tables")
        self.assertEqual(ruled["pages"] if isinstance(ruled["pages"], int) else len(ruled["pages"]), 13)
        self.assertEqual(load("learning-cells2")["study"], "cells-18/2")
        real_eval = load("learning-real-eval")
        self.assertEqual(real_eval["real_docs_in_training"], 0)
        self.assertEqual(real_eval["decision"]["active_profile"], "best")
        self.assertEqual(load("direct-help")["external_calls"], 0)
        self.assertEqual(load("direct-regions")["study"], "signed-region/1")
