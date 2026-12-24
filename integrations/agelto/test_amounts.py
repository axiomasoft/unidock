"""Synthetic fields and published counters only."""
from decimal import Decimal
import json
from pathlib import Path
import unittest

from integrations.agelto.shadow import compare, number, shadow
from tools.progress import report

ROOT = "/Document[1]/Chapters[1]/Chapter[1]/Position[1]"
ITOG = "Itog[1]/ItogRes[1]/Itog[1]/Itog"
REPORT = Path(__file__).resolve().parents[2] / "reports" / "18"


def item(*nodes):
    row = dict(tag="Position", member=1, row=1, attributes={"Number": "A", "Quantity": "2+1"},
               chapter_attributes={"Caption": "F"}, path=ROOT,
               quantities=[dict(path=ROOT+"/Quantity[1]", attributes={"Result": "3"})],
               nodes_v1=[dict(path=f"{ROOT}/{rel}", attributes=attrs) for rel, attrs in nodes])
    return dict(address=dict(v=1, rev="r", snap="s", space="space", part="part2", ref="part2-row1",
                             selector={"kind": "record", "path": ["1"]}), value=row)


class Amounts(unittest.TestCase):
    def test_components_and_saved_alternative(self):
        for attrs, expected in ((dict(Value="1", PZ="11"), "1"), (dict(PZ="4", EM="8"), "4"),
                                (dict(OZ="2", ZM="99", EM="0.5", MT="0,5"), "3")):
            data = compare(item(("PriceCurr[1]", attrs),
                                (ITOG+"[1]", dict(DataType="TotalWithNP", TotalCurr="9,0"))))
            self.assertEqual(data.fields["legacy"].value, Decimal(expected))
            self.assertEqual(data.fields["TotalWithNP"].value, Decimal(9))
            self.assertEqual(data.checks["extended"], expected == "3")
            self.assertFalse(data.checks["same_as_legacy"])
            self.assertIn((ROOT+"/Quantity[1]", "Result"), data.fields["extended"].sources)

    def test_resource_rounding_and_omissions(self):
        data = compare(item(
            ("Resources[1]/Tzr[1]", dict(Quantity="-1E-2")),
            ("Resources[1]/Tzr[1]/PriceCurr[1]", dict(Value="1.5")),
            ("Resources[1]/Tzr[2]", dict(Quantity="3")),
            ("Resources[1]/Tzr[2]/PriceCurr[1]", dict(Value="1")),
            ("Resources[2]/Mat[1]", dict(Quantity="1")),
            ("Resources[2]/Mch[1]/Tzm2022[1]", dict(Price="100", Quantity="5")),
            ("Resources[2]/Work[1]", dict(Quantity="1")),
            ("Resources[2]/Work[1]/PriceCurr[1]", dict(Value="7"))))
        self.assertEqual(data.fields["legacy"].value, Decimal("2.98"))
        self.assertEqual(data.fields["native"].value, Decimal("2.99"))
        self.assertEqual(data.omitted_resources, (ROOT+"/Resources[2]/Mat[1]",))
        self.assertEqual(len(data.fields["native"].sources), 4)
        self.assertFalse(data.checks["same_rounding"])
        self.assertNotIn("legacy", compare(item(("PriceBase[1]", dict(Value="3")))).fields)

    def test_saved_checks_independent(self):
        nodes = [(f"{ITOG}[{i}]", dict(DataType=k, TotalCurr=str(v))) for i, (k, v) in enumerate(
            [("OT", 10), ("OTM", 2), ("EM", 8), ("TotalPos", 20),
             ("Nacl", 1), ("Plan", 2), ("TotalWithNP", 24)], 1)]
        data = compare(item(*nodes))
        self.assertTrue(data.checks["components"])
        self.assertFalse(data.checks["overheads"])
        with self.assertRaises(ValueError):
            compare(item(*nodes, (ITOG+"[8]", dict(DataType="TotalWithNP", TotalCurr="23"))))

    def test_reject_ambiguous_evidence(self):
        for text in ("=1+1", "3 5", "1e51", "1e-51", "", "inf", "9"*33):
            with self.assertRaises(ValueError):
                number(text)
        for data in (item(("PriceCurr[1]", dict(EM="n/a", MT="3"))),
                     item(("PriceCurr[1]", dict(MT="3")), ("PriceCurr[2]", dict(MT="3"))),
                     item(("../PriceCurr[1]", dict(MT="7")))):
            with self.assertRaises(ValueError):
                compare(data)
        old = item()
        del old["value"]["nodes_v1"]
        with self.assertRaises(ValueError):
            compare(old)

    def test_shadow(self):
        sample = item(("PriceCurr[1]", dict(Value="11")))
        receipt = dict(state="accepted", rev="r")
        address = sample["address"]
        calls = []

        def read(r, q):
            calls.append((r, q))
            if len(calls) > 1:
                raise PermissionError("revoked")
            return dict(state="item", item=sample, space="space", snap="s", rev="r")

        self.assertIsNone(shadow(read, receipt, address))
        self.assertEqual(calls, [])
        self.assertEqual(shadow(read, receipt, address, enabled=True), compare(sample))
        self.assertEqual(calls, [(receipt, {"address": address})])
        with self.assertRaises(PermissionError):
            shadow(read, receipt, address, enabled=True)
        with self.assertRaises(ValueError):
            shadow(read, dict(receipt, rev="new"), address, enabled=True)
        self.assertEqual(len(calls), 2)

    def test_evidence(self):
        def load(name):
            return json.loads((REPORT / (name+".json")).read_bytes())

        totals = load("agelto-gsfx-amounts")["totals"]
        self.assertEqual(totals["position"] + totals["resources"], totals["legacy_amount_value"])
        self.assertEqual(totals["legacy_amount_value"], load("agelto-d18")["totals"]["unmatched"])
        self.assertEqual(totals["saved_extension_checked"] + totals["saved_components_checked"],
                         totals["saved_total"])
        self.assertEqual((totals["rounding_conflicts"], totals["semantic_conflicts"]), (75, 350))
        for mode in ("native", "legacy"):
            runs = report([load("gsfx18"), load("gsfx18-"+mode)])["runs"]
            data = runs["gsfx18_"+mode]["modes"]["code"]
            self.assertEqual(data["vs_previous"]["net_values"], totals[mode+"_amount_value"])
            self.assertEqual(data["totals"]["all"]["value_correct"], totals[mode+"_value"])
            self.assertEqual(data["totals"]["all"]["pair"], 0)
