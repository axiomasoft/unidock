"""Example host policy over the generic D18 projection. No source, labels or network."""
from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP
import re

from adapters.host.tables import decimal


def extract(tables, profiles):
    """Host rules on complete tables, without document identifier, boxes or target strings."""
    result = defaultdict(list)
    for n, table in tables.items():
        by_cell = dict(table.project(profiles))
        lines = set()
        total = None
        for (r, c), reading in by_cell.items():
            text = " ".join(reading.text.split())
            span = table.cells[r, c]["value"]["observation"]["columns"]
            if span == [0, table.columns]:
                match = re.fullmatch(r"Раздел ([0-9]+)[.:] .+", text)
                if match:
                    result["section" + match[1]].append((n, reading))
                if re.fullmatch(r"Глава [0-9]+[.:] .+", text):
                    result["chapter"].append((n, reading))
            if re.fullmatch(r"НДС \([0-9]+%\)", text):
                result["tax"].append((n, reading))
            if c == table.columns - 1 and text.casefold() == "всего":
                total = r
            if c == 1 and (r, 2) in by_cell:
                lines.add(r)
        if total is None:
            continue
        for i, r in enumerate(sorted(r for r in lines if r > total), 1):
            for role, col in (("position", 0), ("name", 2), ("amount", table.columns - 1)):
                if (r, col) in by_cell:
                    result[role + str(i)].append((n, by_cell[r, col]))
    return {k: v[0] for k, v in result.items() if len(v) == 1}


def percent_check(selected):
    # Independent arithmetic consistency of the two proposed rows, not a proof of semantics.
    if not {"amount1", "name2", "amount2"} <= selected.keys():
        return "missing"
    rate = re.search(r"([0-9]+(?:,[0-9]+)?)%$", selected["name2"][1].text)
    base, amount = (decimal(selected[k][1].text) for k in ("amount1", "amount2"))
    if not rate or base is None or amount is None or decimal(rate[1]) is None:
        return "unparsed"
    expected = (base * decimal(rate[1]) / 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return "consistent" if expected == amount else "mismatch"
