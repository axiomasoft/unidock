"""Unit tests for native snapshot builder fixes (SST, BIFF8 merges, formula/error/empty, floats)."""

from __future__ import annotations

import unittest

from benchmarks.corpus.snapshot_native_builders import build_sheet_blocks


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


if __name__ == "__main__":
    unittest.main()
