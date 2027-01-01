"""Unit tests for native snapshot builder fixes (SST, BIFF8 merges, formula/error/empty, floats)."""

from __future__ import annotations

import unittest

from benchmarks.corpus.snapshot_completeness import audit_native_completeness
from benchmarks.corpus.snapshot_docx_builder import build_docx_blocks
from benchmarks.corpus.snapshot_native_builders import (
    build_sheet_blocks,
    build_structured_blocks,
    native_result_to_pages,
)
from benchmarks.corpus.snapshot_rtf_builder import (
    DelimitedTablePolicy,
    RtfTablePolicy,
    build_rtf_blocks,
)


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
        self.assertEqual(sblocks[0]["visibility"], "hidden")
        self.assertEqual(sblocks[1]["role"], "table")
        self.assertEqual(sblocks[1]["text"], "Ext")
        self.assertEqual(sblocks[1]["visibility"], "hidden")
        self.assertEqual(sblocks[1]["table"]["cells"][0]["row"], 1)
        self.assertEqual(sblocks[1]["table"]["cells"][0]["col"], 1)
        self.assertEqual(sblocks[1]["table"]["cells"][0]["text"], "123.45")

    def test_rtf_delimited_table_parsing_and_false_positive_guard(self) -> None:
        records = [
            {"row": 1, "text": "Title line"},
            {"row": 2, "text": "A | B | C"},
            {"row": 3, "text": "--- | --- | ---"},
            {"row": 4, "text": "1 | Item | 12,50"},
            {"row": 5, "text": "2 | Zero | 0"},
            {"row": 6, "text": "Note with single | separator"},
            {"row": 7, "text": "Outer | only | two"},
            {"row": 8, "text": "Different | col"},
        ]
        blocks = build_rtf_blocks("part1", records, delimited_policy=DelimitedTablePolicy())
        self.assertEqual(
            [b["role"] for b in blocks],
            ["title", "table", "paragraph", "paragraph", "paragraph"],
        )
        tbl = blocks[1]["table"]
        self.assertEqual((tbl["rows"], tbl["cols"]), (3, 3))
        by_rc = {(c["row"], c["col"]): c for c in tbl["cells"]}
        self.assertEqual(by_rc[(1, 2)]["text"], "12,50")
        self.assertTrue(by_rc[(1, 2)]["critical"])
        self.assertEqual(by_rc[(2, 2)]["value_state"], "zero")
        self.assertTrue(by_rc[(2, 2)]["critical"])
        self.assertEqual(blocks[2]["text"], "Note with single | separator")

        # Markdown rows with outer pipes also strip cleanly.
        md_blocks = build_rtf_blocks(
            "part2",
            [
                {"row": 1, "text": "| Col1 | Col2 |"},
                {"row": 2, "text": "| :--- | ---: |"},
                {"row": 3, "text": "| Alpha | 42 |"},
            ],
        )
        self.assertEqual(len(md_blocks), 1)
        self.assertEqual(md_blocks[0]["role"], "table")
        self.assertEqual((md_blocks[0]["table"]["rows"], md_blocks[0]["table"]["cols"]), (2, 2))

    def test_native_completeness_audit_passes_and_detects_truncation_or_missing_sheet(self) -> None:
        parts = [
            {"part": "sheet1", "locator": {"kind": "worksheet", "name": "S1"}},
            {"part": "sheet2", "locator": {"kind": "worksheet", "name": "S2"}},
        ]
        blocks_by_part = {
            "sheet1": [
                {
                    "cells": {
                        "A1": {"cell": "A1", "type": "s", "cache": {"state": "present", "lexeme": "h"}},
                        "A5": {"cell": "A5", "type": "n", "cache": {"state": "present", "lexeme": "10"}},
                    }
                }
            ],
            "sheet2": [
                {
                    "cells": {
                        "B2": {"cell": "B2", "type": "n", "cache": {"state": "present", "lexeme": "7"}},
                    }
                }
            ],
        }
        full_pages = [
            {
                "page": 1,
                "blocks": [
                    {
                        "block_id": "sheet1:table",
                        "role": "table",
                        "address_ref": "sheet1",
                        "table": {"rows": 5, "cols": 1, "cells": [{"row": 0, "col": 0}, {"row": 4, "col": 0}]},
                    }
                ],
            },
            {
                "page": 2,
                "blocks": [
                    {
                        "block_id": "sheet2:table",
                        "role": "table",
                        "address_ref": "sheet2",
                        "table": {"rows": 2, "cols": 2, "cells": [{"row": 1, "col": 1}]},
                    }
                ],
            },
        ]
        self.assertEqual(audit_native_completeness("xlsx", parts, blocks_by_part, full_pages), [])

        truncated_pages = [
            {
                "page": 1,
                "blocks": [
                    {
                        "block_id": "sheet1:table",
                        "role": "table",
                        "address_ref": "sheet1",
                        "table": {"rows": 2, "cols": 1, "cells": [{"row": 0, "col": 0}]},
                    }
                ],
            }
        ]
        issues = audit_native_completeness("xlsx", parts, blocks_by_part, truncated_pages)
        self.assertEqual(len(issues), 2)
        by_type = {item["type"]: item for item in issues}
        self.assertEqual(by_type["sheet_completeness_mismatch"]["part"], "sheet1")
        self.assertEqual(by_type["sheet_completeness_mismatch"]["expected_rows"], 5)
        self.assertEqual(by_type["sheet_completeness_mismatch"]["actual_rows"], 2)
        self.assertEqual(by_type["missing_worksheet"]["part"], "sheet2")

    def test_native_builders_flag_dangling_fragment_bad_end_and_block_truncation(self) -> None:
        # 1. Dangling >1 MiB fragment without last=true must raise discrepancy + gap block.
        frag_res = {
            "parts": [{"part": "sheet1", "locator": {"kind": "worksheet", "name": "S1"}}],
            "blocks": [
                {
                    "part": "sheet1",
                    "data": {"record": "rec1", "segment": 0, "last": False, "fragment": '{"row":1'},
                }
            ],
            "gaps": [],
        }
        f_pages, f_discs = native_result_to_pages("xlsx", frag_res)
        self.assertTrue(any(d["type"] == "truncated_fragment" for d in f_discs))
        self.assertTrue(any(b["role"] == "unreadable" for b in f_pages[-1]["blocks"]))

        # 2. Missing/mismatched End frame in result must flag incomplete_reader_stream.
        bad_end_res = {
            "parts": [{"part": "sheet1", "locator": {"kind": "worksheet", "name": "S1"}}],
            "blocks": [],
            "gaps": [],
            "end": {"op": "End", "count": 2},
        }
        _e_pages, e_discs = native_result_to_pages("xlsx", bad_end_res)
        self.assertTrue(any(d["type"] == "incomplete_reader_stream" for d in e_discs))

        # 3. build_structured_blocks truncation limit records discrepancy + gap block.
        discs: list[dict] = []
        sblocks = build_structured_blocks(
            "part1",
            [{"row": i, "text": f"line {i}"} for i in range(1, 6)],
            limit=3,
            discrepancies=discs,
        )
        self.assertEqual(len(discs), 1)
        self.assertEqual(discs[0]["type"], "part_truncated")
        self.assertEqual(discs[0]["total_records"], 5)
        self.assertEqual(sblocks[-1]["role"], "unreadable")
        self.assertEqual(sblocks[-1]["value_state"], "gap")

    def test_read_native_document_fails_closed_on_corrupt_or_incomplete_worker_stream(self) -> None:
        import os
        import stat
        import sys
        from pathlib import Path

        from benchmarks.corpus.snapshot_native import read_native_document
        from ops.scratch import Scratch

        script = r"""#!__PY__
import hashlib, json, os, struct, sys
mode = os.environ.get("FAKE_RW_MODE", "ok")
def wr(pipe, obj):
    raw = json.dumps(obj, separators=(",", ":"), sort_keys=True).encode("utf-8")
    pipe.write(struct.pack(">I", len(raw)) + raw)
    pipe.flush()
def rd(pipe):
    hdr = pipe.read(4)
    n = struct.unpack(">I", hdr)[0]
    return json.loads(pipe.read(n).decode("utf-8"))
manifest = {"formats": ["txt"], "limits": {"read_bytes": 1024}, "protocol": "reader/1"}
if len(sys.argv) > 1 and sys.argv[1] == "describe":
    print(json.dumps(manifest))
    sys.exit(0)
inp, out = sys.stdin.buffer, sys.stdout.buffer
hello = rd(inp)
wr(out, hello)
cmd = rd(inp)
inp.read(cmd["bytes"])
if cmd["op"] == "probe":
    wr(out, {"op": "probe_result", "result": "supported", "format": "txt"})
    sys.exit(0)
wr(out, {"op": "Part", "part": "part1", "ordinal": 0, "locator": {"kind": "text"}})
rd(inp)
body = json.dumps({"row": 1, "text": "hi"}, separators=(",", ":")).encode("utf-8")
sha = "0" * 64 if mode == "bad_sha" else hashlib.sha256(body).hexdigest()
wr(out, {"op": "Block", "part": "part1", "n": 0, "bytes": len(body), "sha": sha})
out.write(struct.pack(">I", len(body)) + body)
out.flush()
rd(inp)
if mode == "crash_no_end":
    sys.exit(1)
if mode == "exit0_no_end":
    sys.exit(0)
count = 9 if mode == "wrong_count" else 1
wr(out, {"op": "End", "count": count, "proof": "a" * 64})
"""
        with Scratch() as tmp:
            worker_p = Path(tmp) / "fake_worker.py"
            worker_p.write_text(script.replace("__PY__", sys.executable), encoding="utf-8")
            worker_p.chmod(worker_p.stat().st_mode | stat.S_IXUSR)
            orig_mode = os.environ.get("FAKE_RW_MODE")
            try:
                for mode, pattern in (
                    ("crash_no_end", "reader_worker_missing_end"),
                    ("exit0_no_end", "reader_worker_missing_end"),
                    ("wrong_count", "reader_worker_part_count_mismatch"),
                    ("bad_sha", "reader_worker_block_sha_mismatch"),
                ):
                    os.environ["FAKE_RW_MODE"] = mode
                    with self.assertRaisesRegex(RuntimeError, pattern):
                        read_native_document(b"hello", worker_bin=worker_p)
                os.environ["FAKE_RW_MODE"] = "ok"
                ok = read_native_document(b"hello", worker_bin=worker_p)
                self.assertEqual(ok["end"]["count"], 1)
                self.assertEqual(len(ok["blocks"]), 1)
            finally:
                if orig_mode is None:
                    os.environ.pop("FAKE_RW_MODE", None)
                else:
                    os.environ["FAKE_RW_MODE"] = orig_mode

    def test_visual_provider_cache_rejects_bad_sha_and_malformed_payload(self) -> None:
        import json
        from pathlib import Path

        from benchmarks.corpus.snapshot_visual_provider import _load_valid_cache_entry
        from ops.scratch import Scratch

        with Scratch() as tmp:
            cf = Path(tmp) / "p1.json"
            cf.write_text(json.dumps({"source_sha": "b" * 64, "payload": {"blocks": []}}), encoding="utf-8")
            self.assertIsNone(_load_valid_cache_entry(cf, "a" * 64))
            cf.write_text(json.dumps({"source_sha": "a" * 64, "payload": {"blocks": "nope"}}), encoding="utf-8")
            self.assertIsNone(_load_valid_cache_entry(cf, "a" * 64))
            cf.write_text("{broken json", encoding="utf-8")
            self.assertIsNone(_load_valid_cache_entry(cf, "a" * 64))
            cf.write_text(json.dumps({"source_sha": "a" * 64, "payload": {"blocks": []}}), encoding="utf-8")
            self.assertIsNotNone(_load_valid_cache_entry(cf, "a" * 64))


if __name__ == "__main__":
    unittest.main()
