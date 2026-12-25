"""No inference, production documents, or use of withdrawn models in these checks."""

import json
import unittest
from collections import Counter
from pathlib import Path

from adapters.wire import sha
from ops.scratch import Scratch

from .cell_cycle import program
from .cells import STUDY, UNITS, CellLedger, cells, components, evaluate, reason, tile
from .cycle import render
from .isolate import ROOT
from .synthetic import PROCESSORS, png


class CellTests(unittest.TestCase):
    def test_layout_and_fonts(self):
        rows = list(cells("probe", 0))
        self.assertEqual(len(rows), 96)
        self.assertEqual(len({r["address"]["crop_sha"] for r in rows}), 96)
        self.assertEqual(
            Counter(r["address"]["turn_cw"] for r in rows),
            dict.fromkeys((0, 90, 180, 270), 24),
        )
        self.assertEqual({r["address"]["tilt_ccw"] for r in rows}, {-2, -1, 0, 1, 2})
        for row in rows:
            addr = row["address"]
            strip = tile(row["cell"], addr["turn_cw"], addr["line"])
            self.assertEqual(png(strip), row["raw"])
            self.assertEqual(sha(png(strip.crop(addr["polygon"]))), addr["crop_sha"])
            self.assertNotEqual(strip.getextrema()[0][0], 255)
        for unit in UNITS:
            self.assertTrue(any(r["truth"].endswith(unit) for r in rows))
        with self.assertRaisesRegex(ValueError, "geometry"):
            tile(rows[0]["cell"], 15, 0)
        with self.assertRaisesRegex(ValueError, "schedule"):
            next(cells("probe", 2))

    def test_ledger(self):
        with Scratch() as tmp:
            root = Path(tmp)
            store = CellLedger(root)
            a, b = list(cells("train", 1, "a" * 32))[:2]
            with self.assertRaisesRegex(ValueError, "synthetic cells"):
                store.collect(next(render("train", 1)), "-", "unknown")
            with self.assertRaisesRegex(ValueError, "cell transform"):
                store.collect({**a, "raw": b["raw"]}, None, "control")
            self.assertTrue(store.collect(a, "?", "control"))
            self.assertFalse(store.collect(a, "?", "control"))
            self.assertTrue(store.collect(b, "?", "control"))
            target = a["address"]
            self.assertEqual(sha(store.resolve(target)), target["crop_sha"])
            issue = sha([target, "general"])
            grant = sha([issue, "general", PROCESSORS[0]])
            store.journal.append("grant.revoked", grant, store.permissions[grant])
            for processor, expected in zip(PROCESSORS, (1, 2), strict=True):
                folder, _ = store.authority.export(
                    root / "datasets", "general", processor, store.resolve
                )
                self.assertEqual(len(store.authority.open(folder)["rows"]), expected)

    def test_score(self):
        a, b = list(cells("probe", 0))[:2]
        baseline = {a["address"]["crop_sha"]: a["truth"]}
        new = {b["address"]["crop_sha"]: b["truth"]}
        scores = evaluate([a, b], new, baseline)
        self.assertEqual((scores["gained"], scores["lost"], scores["whole"]), (1, 1, 0))
        self.assertEqual(evaluate([a, b], new | baseline, baseline)["whole"], 1)
        with self.assertRaisesRegex(ValueError, "incomplete cells"):
            evaluate([a], new, baseline)
        self.assertEqual(reason("0,8 кг", "0,8 м"), "unit")

    def test_new_population(self):
        with self.assertRaisesRegex(ValueError, "schedule"):
            next(cells("train", 1))
        first = next(cells("train", 1, "a" * 32))
        repeat = next(cells("train", 1, "a" * 32))
        another = next(cells("train", 1, "b" * 32))
        self.assertEqual(first["address"], repeat["address"])
        self.assertNotEqual(
            first["address"]["crop_sha"], another["address"]["crop_sha"]
        )

    def test_components(self):
        rows = [{"address": {"crop_sha": "a"}, "truth": "-6 789,00 кг"}]
        for text, number, unit in [
            ("-6 789,00 кг", 1, 1),
            ("6 789,00 кг", 0, 1),
            ("-6 789,00 м", 1, 0),
            ("-6 789,00 кг 10", 0, 0),
            (None, 0, 0),
        ]:
            score = components(rows, {"a": text})
            self.assertEqual(score["exact_numbers"], number)
            self.assertEqual(score["exact_negative"], number)
            self.assertEqual(score["exact_decimals"], number)
            self.assertEqual(score["exact_units"], unit)

    def test_report(self):
        reports = ROOT / "target/reports"
        prev_path = reports / "learning-cells.json"
        doc_path = reports / "learning-cells2.json"
        legacy_path = reports / "learning.json"
        if not (prev_path.is_file() and doc_path.is_file() and legacy_path.is_file()):
            self.skipTest("no local report artifacts in target/reports/")
        previous = json.loads(prev_path.read_bytes())
        doc = json.loads(doc_path.read_bytes())
        for group in ("cells", "legacy"):
            self.assertEqual(
                doc["results"][group]["probe"], previous["results"][group]["probe"]
            )
            for name in ("best", "e05", "paddle"):
                self.assertEqual(
                    doc["results"][group]["readings"][name],
                    previous["results"][group]["readings"][name],
                )
        for processor in PROCESSORS:
            self.assertNotEqual(
                doc["sets"][processor]["id"], previous["sets"][processor]["id"]
            )
        self.assertEqual(doc["training"], program())
        self.assertEqual(doc["study"], STUDY)
        self.assertTrue(doc["synthetic"])
        self.assertFalse(doc["release"])
        self.assertEqual(doc["families"], {"train": 3, "probe": 2})
        self.assertEqual(sum(doc["observations"].values()), 192)
        for processor in PROCESSORS:
            run, repeat = doc["runs"][processor], doc["repeat"][processor]
            self.assertEqual(run["dataset"], repeat["dataset"])
            self.assertEqual(run["dataset"], doc["sets"][processor]["id"])
            self.assertEqual(doc["sets"][processor]["rows"], 192)
            self.assertEqual(doc["withdrawal"]["remaining"][processor]["rows"], 191)
            self.assertEqual(
                doc["withdrawal"]["remaining"][processor]["skipped"],
                {"expired or revoked": 1},
            )
        self.assertEqual(
            doc["runs"][PROCESSORS[0]]["artifacts"],
            doc["repeat"][PROCESSORS[0]]["artifacts"],
        )
        self.assertEqual(
            doc["runs"][PROCESSORS[1]]["weights"],
            doc["repeat"][PROCESSORS[1]]["weights"],
        )
        self.assertEqual(
            doc["runs"][PROCESSORS[1]]["artifacts"]["comma.tflite"],
            doc["repeat"][PROCESSORS[1]]["artifacts"]["comma.tflite"],
        )
        self.assertEqual(
            doc["withdrawal"]["blocked"],
            {
                "tesseract-numbers": ["integer", "numbers"],
                "keras-comma": ["keras", "litert"],
            },
        )
        self.assertLess(doc["conversion_max_error"], 1e-4)
        legacy = json.loads(legacy_path.read_bytes())
        self.assertEqual(doc["results"]["legacy"]["probe"], legacy["probe"])
        for group, n in (("legacy", 48), ("cells", 96)):
            metrics = doc["results"][group]["readings"]
            for row in metrics.values():
                self.assertEqual(row["assigned"], n)
                self.assertEqual(sum(row["errors"].values()), n)
                self.assertEqual(row["correct"], row["errors"].get("exact", 0))
                self.assertEqual(
                    row["gained"] - row["lost"],
                    row["correct"] - metrics["best"]["correct"],
                )
                self.assertEqual(row["confirmed"], 0)
                self.assertLessEqual(row["whole"] * 2, row["correct"])
                self.assertEqual(row["cells"], 48 if group == "cells" else 0)
