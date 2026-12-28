"""Unit tests for native snapshot builder fixes (SST, BIFF8 merges, formula/error/empty, floats)."""

from __future__ import annotations

import unittest

from benchmarks.corpus.snapshot_native_builders import build_sheet_blocks
from benchmarks.corpus.snapshot_rtf_builder import build_rtf_blocks


class TestNativeSnapshotBuilders(unittest.TestCase):
    def test_resolves_shared_strings_instead_of_raw_sst_index(self) -> None:
        records = [
            {
                "cells": {
                    "A1": {"cell": "A1", "type": "s", "sst_index": 0, "cache": {"state": "present", "lexeme": "0"}},
                    "B1": {"cell": "B1", "type": "s", "sst_index": 1, "cache": {"state": "present", "lexeme": "1"}},
                },
                "strings": {"A1": "Header", "B1": "Unit"},
            }
        ]
        blocks = build_sheet_blocks("sheet1", records, {"name": "S1", "visibility": "visible"})
        self.assertEqual(len(blocks), 1)
        by_rc = {(c["row"], c["col"]): c for c in blocks[0]["table"]["cells"]}
        self.assertEqual(by_rc[(0, 0)]["text"], "Header")
        self.assertEqual(by_rc[(0, 0)]["value_state"], "present")
        self.assertNotIn("critical", by_rc[(0, 0)])
        self.assertEqual(by_rc[(0, 1)]["text"], "Unit")

    def test_collects_biff8_locator_merges_and_footer_merges_before_cells(self) -> None:
        records = [
            {
                "cells": {
                    "A1": {"cell": "A1", "type": "s", "cache": {"state": "present", "lexeme": "Merged"}},
                    "C2": {"cell": "C2", "type": "s", "cache": {"state": "empty", "lexeme": ""}},
                },
                "strings": {"A1": "Merged"},
            },
            {
                "merge_spans": ["C2:D3"],
                "cells": {},
            },
        ]
        locator = {"name": "Sheet1", "visibility": "visible", "merge_spans": [[0, 1, 0, 2]]}
        blocks = build_sheet_blocks("sheet1", records, locator)
        by_rc = {(c["row"], c["col"]): c for c in blocks[0]["table"]["cells"]}
        self.assertEqual(by_rc[(0, 0)]["rowspan"], 2)
        self.assertEqual(by_rc[(0, 0)]["colspan"], 3)
        self.assertEqual(by_rc[(1, 2)]["rowspan"], 2)
        self.assertEqual(by_rc[(1, 2)]["colspan"], 2)
        self.assertEqual(by_rc[(1, 2)]["value_state"], "empty")

    def test_error_formula_absent_whitespace_and_float_normalization(self) -> None:
        records = [
            {
                "cells": {
                    "A1": {"cell": "A1", "type": "e", "cache": {"state": "error", "lexeme": "#N/A"}},
                    "B1": {
                        "cell": "B1",
                        "type": "n",
                        "cache": {"state": "absent"},
                        "formula": {"source": "'[1]Ext'!B2"},
                    },
                    "C1": {"cell": "C1", "type": "s", "cache": {"state": "present", "lexeme": "   "}},
                    "D1": {"cell": "D1", "type": "n", "cache": {"state": "present", "lexeme": "156252.88999999998"}},
                    "E1": {"cell": "E1", "type": "n", "cache": {"state": "present", "lexeme": "1.6244000000000001E-2"}},
                    "F1": {"cell": "F1", "type": "n", "cache": {"state": "present", "lexeme": "0"}},
                    "G1": {
                        "cell": "G1",
                        "type": "s",
                        "cache": {"state": "empty_string"},
                        "formula": {"source": 'IF(1=1,"","")'},
                    },
                },
            }
        ]
        blocks = build_sheet_blocks("sheet1", records, {"name": "S", "visibility": "visible"})
        by_rc = {(c["row"], c["col"]): c for c in blocks[0]["table"]["cells"]}
        self.assertEqual(by_rc[(0, 0)]["value_state"], "gap")
        self.assertEqual(by_rc[(0, 0)]["text"], "#N/A")
        self.assertNotIn("critical", by_rc[(0, 0)])
        self.assertEqual(by_rc[(0, 1)]["value_state"], "gap")
        self.assertEqual(by_rc[(0, 1)]["text"], "='[1]Ext'!B2")
        self.assertNotIn("critical", by_rc[(0, 1)])
        self.assertNotIn((0, 2), by_rc)
        self.assertEqual(by_rc[(0, 3)]["text"], "156252.89")
        self.assertTrue(by_rc[(0, 3)]["critical"])
        self.assertEqual(by_rc[(0, 4)]["text"], "0.016244")
        self.assertEqual(by_rc[(0, 5)]["value_state"], "zero")
        self.assertTrue(by_rc[(0, 5)]["critical"])
        self.assertEqual(by_rc[(0, 6)]["value_state"], "empty")
        self.assertEqual(by_rc[(0, 6)]["text"], "")

    def test_rtf_builder_groups_compatible_grids_and_merges_spans(self) -> None:
        records = [
            {"row": 1, "text": "Header title"},
            {
                "row": 2,
                "kind": "table_row",
                "irow": 0,
                "table_cells": [
                    {"col": 0, "text": "Item", "right_x": 1000, "vmerge": "start"},
                    {"col": 1, "text": "Amounts", "right_x": 3000},
                ],
            },
            {
                "row": 3,
                "kind": "table_row",
                "irow": 0,
                "table_cells": [
                    {"col": 0, "text": "", "right_x": 1000, "vmerge": "continue"},
                    {"col": 1, "text": "A", "right_x": 2000},
                    {"col": 2, "text": "B", "right_x": 3000},
                ],
            },
            {
                "row": 4,
                "kind": "table_row",
                "irow": 1,
                "table_cells": [
                    {"col": 0, "text": "Row1", "right_x": 1000},
                    {"col": 1, "text": "0", "right_x": 2000},
                    {"col": 2, "text": "125.50", "right_x": 3000},
                ],
            },
            {
                "row": 5,
                "kind": "table_row",
                "irow": 0,
                "table_cells": [
                    {"col": 0, "text": "Sig", "right_x": 2500},
                    {"col": 1, "text": "Name", "right_x": 4500},
                ],
            },
            {"row": 6, "text": "Footer note"},
        ]
        blocks = build_rtf_blocks("part1", records)
        self.assertEqual([b["role"] for b in blocks], ["title", "table", "table", "paragraph"])
        tbl1 = blocks[1]["table"]
        self.assertEqual((tbl1["rows"], tbl1["cols"]), (3, 3))
        by_rc = {(c["row"], c["col"]): c for c in tbl1["cells"]}
        self.assertEqual(by_rc[(0, 0)]["rowspan"], 2)
        self.assertEqual(by_rc[(0, 1)]["colspan"], 2)
        self.assertEqual(by_rc[(2, 1)]["value_state"], "zero")
        self.assertTrue(by_rc[(2, 1)]["critical"])
        self.assertEqual(by_rc[(2, 2)]["text"], "125.50")
        self.assertTrue(by_rc[(2, 2)]["critical"])
        self.assertEqual(blocks[2]["table"]["rows"], 1)

    def test_rtf_builder_handles_header_hidden_and_absent_dashes(self) -> None:
        records = [
            {"row": 1, "kind": "header", "text": "01-"},
            {"row": 2, "text": "Main Title"},
            {
                "row": 3,
                "kind": "table_row",
                "irow": 0,
                "table_cells": [
                    {"col": 0, "text": "–", "right_x": 1000},
                    {"col": 1, "text": "—", "right_x": 2000},
                    {"col": 2, "text": "0", "right_x": 3000},
                ],
            },
            {"row": 4, "text": "Hidden setting", "hidden": True},
        ]
        blocks = build_rtf_blocks("part1", records)
        self.assertEqual([b["role"] for b in blocks], ["header", "title", "table", "paragraph"])
        self.assertEqual(blocks[3]["visibility"], "hidden")
        by_rc = {(c["row"], c["col"]): c for c in blocks[2]["table"]["cells"]}
        self.assertEqual(by_rc[(0, 0)]["value_state"], "absent")
        self.assertNotIn("critical", by_rc[(0, 0)])
        self.assertEqual(by_rc[(0, 1)]["value_state"], "absent")
        self.assertEqual(by_rc[(0, 2)]["value_state"], "zero")


if __name__ == "__main__":
    unittest.main()
