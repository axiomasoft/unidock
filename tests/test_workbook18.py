"""Public arithmetic and addressing checks over synthetic D18 records."""
from fractions import Fraction
import json
from pathlib import Path
import unittest

from adapters.host.workbook import Sheet
from tools.progress import report


def cell(value, source=None, *, master=None, kind="n", hidden=False, merge=None):
    formula = None
    if source is not None:
        attrs = dict(t="shared", si="1") if master else {}
        formula = dict(source=source, attributes=attrs)
    cache = dict(state="absent") if value is None else dict(state="present", lexeme=value)
    return dict(cache=cache, type=kind, style=1, formula=formula, master_cell=master,
                master_anchor="row1" if master else None, merge_origin=merge,
                visibility=dict(sheet="visible", row=False, col=hidden))


def row(i, **cols):
    address = dict(v=1, part="sheet1", rev="r", snap="s", space="first", ref=f"row{i}",
                   selector=dict(kind="record", path=[str(i)]))
    cells = {key+str(i): dict(data, cell=key+str(i)) for key, data in cols.items()}
    return dict(address=address, value=dict(row=i, cells=cells, strings={}))


class Workbook(unittest.TestCase):
    def test_formula_cache_and_dependencies(self):
        sheet = Sheet([row(1, A=cell("-5.55"), B=cell("0", "ROUND(A1/2,2)"),
                           C=cell("-2.78", "B1"), D=cell(None, "SUM(A1:C1)"))])
        b = sheet.calculate("B1")
        self.assertEqual((b.state, b.value, b.dependencies), ("different", Fraction("-2.78"), ("A1",)))
        # A stale cache is never used as an operand of the next cell.
        self.assertEqual(sheet.calculate("C1").state, "equal")
        d = sheet.calculate("D1")
        self.assertEqual((d.state, d.value), ("no_numeric_cache", Fraction("-11.11")))

    def test_shared_relative_and_absolute(self):
        sheet = Sheet([
            row(1, A=cell("2"), B=cell("3"), C=cell("6", "$A1*B$1", master="C1")),
            row(2, A=cell("4"), B=cell("5"), D=cell("24", "", master="C1"))])
        result = sheet.calculate("D2")
        self.assertEqual(result.dependencies, ("A2", "C1"))
        self.assertEqual(result.state, "equal")
        self.assertEqual(sheet.address("C1")["selector"], {"cell": "C1"})

    def test_limits_and_no_external_resolution(self):
        for formula in ("[book.xlsx]Sheet!A3", "1/0", "1+2;", "1 2", "A1", "SUM(A1:XFD1048576)",
                        "1"*3000, "ROUND(1,999)", "B1", "2**5", "1+"):
            sheet = Sheet([row(1, A=cell("3", formula))])
            self.assertIsNone(sheet.calculate("A1").value, formula)
        cycle = Sheet([row(1, A=cell("1", "B1"), B=cell("1", "A1"))])
        self.assertIsNone(cycle.calculate("B1").value)

    def test_layout_selection(self):
        first = row(1, A=cell("3"), B=cell("one\ntwo", kind="inlineStr", merge="B1"))
        first["value"]["merge_spans"] = ["B1:C1"]
        sheet = Sheet([first, row(2, A=cell("4", hidden=True), B=cell("title", kind="str")),
                       row(3, A=cell("7"), B=cell("shadow", kind="str", merge="A3")),
                       row(4, A=cell("9", "8"), B=cell("bad cache", kind="str"))])
        (n, fields), = sheet.project({"A": "number", "B": "text", "D": "number?"})
        self.assertEqual(n, 1)
        self.assertEqual(fields[1]["merged"], "B1:C1")
        self.assertEqual(fields[1]["value"], "one\ntwo")
        self.assertEqual(fields[1]["address"]["ref"], "row1")
        self.assertEqual(fields[1]["address"]["selector"], {"cell": "B1"})
        self.assertIsNone(fields[2])

    def test_mixed_snapshot(self):
        other = row(2)
        other["address"]["snap"] = "elsewhere"
        with self.assertRaises(ValueError):
            Sheet([row(1), other])

    def test_counts(self):
        folder = Path(__file__).resolve().parents[1] / "reports" / "18"
        data = json.loads((folder / "workbook18.json").read_bytes())
        totals = data["totals"]
        self.assertEqual(len(data["documents"]), 31)
        self.assertEqual(totals["cells"], 589803)
        self.assertEqual(sum(v for k, v in totals.items() if k.startswith("result_")), totals["formulas"])
        self.assertEqual(totals["result_equal"]+totals["result_different"], totals["recalculated"])
        progress = report([json.loads((folder / "workbook18-progress.json").read_bytes())])
        scores = progress["runs"]["sheet18"]["modes"]["code"]["totals"]["all"]
        for key in ("value", "wrong", "missing"):
            self.assertEqual(scores[key], totals[key])
        self.assertEqual(scores["pair"], 0)
