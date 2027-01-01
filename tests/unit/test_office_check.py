"""Regression checks for the independent XLSX inventory."""

import unittest
from collections import Counter
from io import BytesIO
from zipfile import ZipFile

from benchmarks.office.office_check import MAIN, rows


def verify_shared_string(index):
    value = "" if index is None else f"<v>{index}</v>"
    raw = f'<c r="A1" t="s">{value}</c>'
    sheet = f'<worksheet xmlns="{MAIN[1:-1]}"><sheetData><row r="1">{raw}</row></sheetData></worksheet>'
    cell = dict(
        cell="A1",
        type="s",
        visibility=dict(row=False, col=False, sheet="visible"),
        formula=None,
        style=None,
        sst_index=index,
        cache=dict(state="present", lexeme=str(index)),
    )
    block = dict(
        row=1,
        hidden=False,
        merge_spans=[],
        cells={"A1": cell},
        ranges={"A1": [sheet.index(raw), sheet.index(raw) + len(raw)]},
        raw={"A1": raw},
        strings={"A1": "text"},
    )
    locator = dict(path="sheet.xml", part="sheet1", visibility="visible")
    counts: Counter[str] = Counter()
    with ZipFile(BytesIO(), "w") as archive:
        archive.writestr(locator["path"], sheet)
        rows(archive, locator, ["text"], [block], counts)
    return counts


class SharedStringTests(unittest.TestCase):
    def test_only_indices_within_the_shared_string_table_are_valid(self):
        self.assertEqual(verify_shared_string(0)["sst_refs"], 1)
        for index in (-1, 1, None):
            with self.subTest(index=index), self.assertRaisesRegex(ValueError, "shared string index"):
                verify_shared_string(index)
