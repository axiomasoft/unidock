"""Unit tests for native snapshot builder fixes (SST, BIFF8 merges, formula/error/empty, floats)."""

from __future__ import annotations

import unittest

from benchmarks.corpus.snapshot_docx_builder import build_docx_blocks
from benchmarks.corpus.snapshot_native_builders import (
    build_sheet_blocks,
    build_structured_blocks,
    native_result_to_pages,
)
from benchmarks.corpus.snapshot_rtf_builder import RtfTablePolicy, build_rtf_blocks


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

    def test_docx_builder_handles_spans_multipara_hidden_and_roles(self) -> None:
        records = [
            {
                "path": "/document[1]/body[1]/tbl[1]/tr[1]/tc[1]/tcPr[1]/gridSpan[1]",
                "tag": "gridSpan",
                "attributes": {"w:val": "2"},
            },
            {
                "path": "/document[1]/body[1]/tbl[1]/tr[1]/tc[1]/tcPr[1]/vMerge[1]",
                "tag": "vMerge",
                "attributes": {"w:val": "restart"},
            },
            {"path": "/document[1]/body[1]/tbl[1]/tr[1]/tc[1]/p[1]/r[1]/t[1]", "tag": "t", "text": "Line1"},
            {"path": "/document[1]/body[1]/tbl[1]/tr[1]/tc[1]/p[2]/r[1]/t[1]", "tag": "t", "text": "Line2"},
            {"path": "/document[1]/body[1]/tbl[1]/tr[1]/tc[2]/p[1]/r[1]/t[1]", "tag": "t", "text": "100"},
            {
                "path": "/document[1]/body[1]/tbl[1]/tr[2]/tc[1]/tcPr[1]/gridSpan[1]",
                "tag": "gridSpan",
                "attributes": {"w:val": "2"},
            },
            {"path": "/document[1]/body[1]/tbl[1]/tr[2]/tc[1]/tcPr[1]/vMerge[1]", "tag": "vMerge", "attributes": {}},
            {"path": "/document[1]/body[1]/tbl[1]/tr[2]/tc[2]/p[1]/r[1]/t[1]", "tag": "t", "text": "200"},
            {"path": "/document[1]/body[1]/p[1]/r[1]/t[1]", "tag": "t", "text": "Hidden note", "hidden": True},
        ]
        blocks = build_docx_blocks("part1", records, part_path="word/document.xml")
        self.assertEqual([b["role"] for b in blocks], ["table", "paragraph"])
        tbl = blocks[0]["table"]
        self.assertEqual((tbl["rows"], tbl["cols"]), (2, 3))
        by_rc = {(c["row"], c["col"]): c for c in tbl["cells"]}
        self.assertEqual(by_rc[(0, 0)]["colspan"], 2)
        self.assertEqual(by_rc[(0, 0)]["rowspan"], 2)
        self.assertEqual(by_rc[(0, 0)]["text"], "Line1\nLine2")
        self.assertEqual(by_rc[(0, 2)]["text"], "100")
        self.assertEqual(by_rc[(1, 2)]["text"], "200")
        self.assertEqual(blocks[1]["visibility"], "hidden")

        hdr_blocks = build_docx_blocks(
            "part2",
            [{"path": "/hdr[1]/p[1]/r[1]/t[1]", "tag": "t", "text": "Header"}],
            part_path="word/header1.xml",
        )
        self.assertEqual(hdr_blocks[0]["role"], "header")

    def test_rtf_builder_snaps_jittered_column_edges_and_marks_hidden_table(self) -> None:
        records = [
            {
                "row": 1,
                "kind": "table_row",
                "irow": 0,
                "table_cells": [
                    {"col": 0, "text": "A", "right_x": 1000, "hidden": True},
                    {"col": 1, "text": "B", "right_x": 3000, "hidden": True},
                ],
            },
            {
                "row": 2,
                "kind": "table_row",
                "irow": 1,
                "table_cells": [
                    {"col": 0, "text": "C", "right_x": 1012, "hidden": True},
                    {"col": 1, "text": "D", "right_x": 2992, "hidden": True},
                ],
            },
        ]
        blocks = build_rtf_blocks("part1", records, policy=RtfTablePolicy(edge_tolerance_twips=20))
        self.assertEqual(blocks[0]["table"]["cols"], 2)
        self.assertEqual(blocks[0]["visibility"], "hidden")

    def test_native_gap_policy_and_supplementary_ooxml_records(self) -> None:
        # Informational biff_formula_projection suppressed when sheet has zero gap cells.
        clean_res = {
            "parts": [{"part": "sheet1", "locator": {"kind": "worksheet", "name": "S1"}}],
            "blocks": [
                {
                    "part": "sheet1",
                    "data": {
                        "cells": {
                            "A1": {
                                "cell": "A1",
                                "type": "n",
                                "cache": {"state": "present", "lexeme": "42"},
                                "formula": {"source": "SUM(B1:B2)"},
                            }
                        }
                    },
                }
            ],
            "gaps": [{"part": "sheet1", "reason": "biff_formula_projection"}],
        }
        pages, discs = native_result_to_pages("xls", clean_res)
        self.assertEqual(discs, [])
        self.assertEqual(len(pages[0]["blocks"]), 1)

        # Genuine gap cell or biff_drawing_or_note must remain recorded.
        bad_res = {
            "parts": [{"part": "sheet1", "locator": {"kind": "worksheet", "name": "S1"}}],
            "blocks": [
                {
                    "part": "sheet1",
                    "data": {
                        "cells": {
                            "A1": {"cell": "A1", "type": "n", "cache": {"state": "absent"}, "formula": {"source": "B1"}}
                        }
                    },
                }
            ],
            "gaps": [{"part": "sheet1", "reason": "biff_formula_projection"}],
        }
        _pages2, discs2 = native_result_to_pages("xls", bad_res)
        self.assertEqual(len(discs2), 1)
        self.assertEqual(discs2[0]["reason"], "biff_formula_projection")

        # Drawing gap stays even with clean cells.
        draw_res = dict(clean_res, gaps=[{"part": "sheet1", "reason": "biff_drawing_or_note"}])
        _pages3, discs3 = native_result_to_pages("xls", draw_res)
        self.assertEqual(len(discs3), 1)

        # Empty non-worksheet DOCX .rels part is skipped and pages renumbered sequentially.
        docx_res = {
            "parts": [
                {"part": "part1", "locator": {"path": "word/document.xml"}},
                {"part": "part2", "locator": {"path": "word/_rels/document.xml.rels"}},
                {"part": "part3", "locator": {"path": "word/footnotes.xml"}},
            ],
            "blocks": [
                {"part": "part1", "data": {"path": "/document[1]/body[1]/p[1]/r[1]/t[1]", "tag": "t", "text": "Body"}},
                {
                    "part": "part3",
                    "data": {"path": "/footnotes[1]/footnote[1]/p[1]/r[1]/t[1]", "tag": "t", "text": "Note"},
                },
            ],
            "gaps": [],
        }
        dpages, ddiscs = native_result_to_pages("docx", docx_res)
        self.assertEqual(ddiscs, [])
        self.assertEqual([p["page"] for p in dpages], [1, 2])
        self.assertEqual(dpages[1]["blocks"][0]["role"], "footnote")

        # Supplementary OOXML records format cleanly and group external_link_cache into tables.
        sblocks = build_structured_blocks(
            "member11",
            [
                {"kind": "external_link_target", "target": "book.xlsx", "target_mode": "External", "row": 1},
                {"kind": "external_link_cache", "sheet_name": "Ext", "cell": "B2", "lexeme": "123.45", "row": 2},
            ],
        )
        self.assertEqual(len(sblocks), 2)
        self.assertEqual(sblocks[0]["text"], "external_link:book.xlsx (External)")
        self.assertEqual(sblocks[1]["role"], "table")
        self.assertEqual(sblocks[1]["text"], "Ext")
        self.assertEqual(sblocks[1]["table"]["cells"][0]["row"], 1)
        self.assertEqual(sblocks[1]["table"]["cells"][0]["col"], 1)
        self.assertEqual(sblocks[1]["table"]["cells"][0]["text"], "123.45")


if __name__ == "__main__":
    unittest.main()
