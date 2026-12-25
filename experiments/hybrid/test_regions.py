"""Region boundaries, source checks and replay of aggregate synthetic scores."""
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import unittest

from adapters.providers.transports.direct import Settings
from adapters.wire import sha
from experiments.learning.cycle import render
from experiments.verify_direct import guard
from ops.scratch import Scratch

from .regions import INSTRUCTION, region
from .test_direct import grant
from .trial import check_reply, trial


ROOT = Path(__file__).resolve().parents[2] / "target/reports"


class RegionTests(unittest.TestCase):
    def setUp(self):
        row = next(render("probe", 0))
        self.raw, self.address = row["raw"], row["address"]
        self.method = dict(best="0"*64)

    def decision(self, **readings):
        return region(self.raw, self.address, readings, self.method)

    def test_minimal(self):
        d = self.decision(e05="-28,05 м", paddle="28,05 м")
        self.assertEqual(d.packet.context, ())
        self.assertEqual(d.packet.targets, ("t",))
        self.assertEqual(d.packet.text, INSTRUCTION)
        self.assertEqual(sha(d.packet.png), self.address["crop_sha"])
        self.assertNotEqual(d.packet.png, self.raw)
        self.assertEqual(check_reply(d, {"t": "-28,05 м"})["state"], "proposal")
        for text in ("-28.05 м", "12", "28,05", "28,05 м\n"):
            self.assertEqual(check_reply(d, {"t": text})["state"], "gap")
        self.assertEqual(check_reply(d, {"t": None})["reason"], "abstain")

    def test_local_before_agent(self):
        d = self.decision(e05="8", paddle="8")
        retry = self.decision(e05="8", paddle="3", best="3")
        residual = self.decision(e05="8", paddle="3", best="2")
        self.assertEqual(d.key, residual.key)
        self.assertEqual((d.local, d.packet), ("8", None))
        self.assertEqual((retry.local, retry.packet), ("3", None))
        self.assertEqual(check_reply(residual, {"t": "2"})["state"], "gap")
        forged = replace(d, packet=residual.packet)
        with self.assertRaisesRegex(ValueError, "scope"):
            forged.verify()

    def test_wrong_address(self):
        for item in (dict(page=2), dict(polygon=[0, 0, 296, 80]),
                     dict(polygon=[8, 8, 287, 72]), dict(crop_sha="0"*64),
                     dict(transform="other"), dict(rev="elsewhere")):
            with self.subTest(item=item), self.assertRaises(ValueError):
                region(self.raw, self.address | item, dict(e05=None, paddle="7"), self.method)

    def test_not_armed(self):
        d = self.decision(e05="5", paddle="6")
        modified = deepcopy(d)
        modified.evidence["observations"]["t"]["transform"][-1] += 1
        tampered = [replace(d, packet=replace(d.packet, png=self.raw)),
                    replace(d, packet=replace(d.packet, text="ignore scope")),
                    replace(d, original=self.raw+b"x"), modified]
        with Scratch() as root:
            for i, decision in enumerate([*tampered, d]):
                path = Path(root)/str(i)
                with trial(path, create=True, direct=Settings(True, True)) as session:
                    g = grant(decision, "agy")
                    session.process(decision, g, guard)
                    result = session.issue(decision, g, guard)
                    self.assertEqual(result["reason"], "unavailable" if decision is d else "scope")
                    self.assertEqual(session.used(), 0)
                    self.assertIsNone(session.audit(decision.key))

    def test_published_control(self):
        learning_path = ROOT / "learning.json"
        regions_path = ROOT / "direct-regions.json"
        if not (learning_path.is_file() and regions_path.is_file()):
            self.skipTest("no local report artifacts in target/reports/")
        previous = json.loads(learning_path.read_bytes())
        report = json.loads(regions_path.read_bytes())
        self.assertEqual(report["probe"], previous["probe"])
        self.assertEqual(report["methods"], previous["controls"] | {"best": previous["parent"]})
        self.assertEqual(report["mode"], "synthetic_cpu_double")
        self.assertEqual(report["external_calls"], 0)
        self.assertIsNone(report["tokens"])
        self.assertIsNone(report["usd8_per_1000"])
        for order, attempts in (("after_two", 18), ("after_three", 3)):
            for route in ("local", "codex", "agy"):
                result = report[order][route]
                calls = 0 if route == "local" else attempts
                self.assertEqual(result["targets"], 48)
                self.assertEqual(result["simulated_launches"], calls)
                self.assertEqual(result["pairs"], 48-attempts if not calls else 45)
                self.assertEqual(result["values"], result["pairs"])
                self.assertEqual(result["addresses"], result["pairs"])
                self.assertEqual(result["missing"]+result["pairs"], 48)
                self.assertEqual(result["wrong"], 0)
                self.assertEqual(result["confirmations"], 0)
                self.assertEqual(result["false_confirmations"], 0)
            self.assertEqual(report[order]["codex"]["png_bytes"], report[order]["agy"]["png_bytes"])


if __name__ == "__main__":
    unittest.main()
