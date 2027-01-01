"""Regression tests for wide multi-sheet Excel completeness, fail-closed framing, and overlay dedupe."""

from __future__ import annotations

import json
import os
import stat
import sys
import unittest
from pathlib import Path

from adapters.host.review.office_overlays import align_snapshot_to_pdf_spans
from benchmarks.corpus.snapshot_native import (
    DEFAULT_WORKER_BIN,
    read_native_document,
    synthesize_native_snapshot,
)
from benchmarks.corpus.snapshot_native_builders import native_result_to_pages
from ops.scratch import Scratch

_ROOT = Path(__file__).resolve().parents[2]


def _make_cell(ref: str, text: str, ctype: str = "s") -> dict:
    return {"cell": ref, "type": ctype, "cache": {"state": "present", "lexeme": text}}


_FAKE_WORKER_TMPL = r"""#!__PY__
import hashlib, json, os, struct, sys
mode = os.environ.get("FAKE_RW_EDGE_MODE", "ok")
def wr(pipe, obj):
    raw = json.dumps(obj, separators=(",", ":"), sort_keys=True).encode("utf-8")
    pipe.write(struct.pack(">I", len(raw)) + raw)
    pipe.flush()
def rd(pipe):
    hdr = pipe.read(4)
    n = struct.unpack(">I", hdr)[0]
    return json.loads(pipe.read(n).decode("utf-8"))
manifest = {"formats": ["xlsx"], "limits": {"read_bytes": 4096}, "protocol": "reader/1"}
if len(sys.argv) > 1 and sys.argv[1] == "describe":
    print(json.dumps(manifest))
    sys.exit(0)
inp, out = sys.stdin.buffer, sys.stdout.buffer
hello = rd(inp)
wr(out, hello)
cmd = rd(inp)
inp.read(cmd["bytes"])
if cmd["op"] == "probe":
    wr(out, {"op": "probe_result", "result": "supported", "format": "xlsx"})
    sys.exit(0)
wr(out, {"op": "Part", "part": "sheet1", "ordinal": 0, "locator": {"kind": "worksheet", "name": "S1"}})
rd(inp)
body = json.dumps({"row": 1, "cells": {}}, separators=(",", ":")).encode("utf-8")
sha = hashlib.sha256(body).hexdigest()
block_n = 1 if mode == "non_monotonic" else 0
wr(out, {"op": "Block", "part": "sheet1", "n": block_n, "bytes": len(body), "sha": sha})
if mode == "truncated_body":
    sys.exit(0)
out.write(struct.pack(">I", len(body)) + body)
out.flush()
rd(inp)
proof = "not-hex" if mode == "bad_proof" else "a" * 64
wr(out, {"op": "End", "count": 1, "proof": proof})
if mode == "trailing_frame":
    wr(out, {"op": "Gap", "part": "sheet1", "reason": "late"})
"""


class TestExcelCompletenessAndStream(unittest.TestCase):
    def test_wide_multisheet_excel_with_hidden_cols_and_trailing_blanks(self) -> None:
        # Mirror EST-XLSX-LSR-001/002 quirks: 280 cols, hidden cols > 16, wide merges,
        # whitespace-only cells, trailing empty rows after row 505, and a hidden sheet3.
        s1_blocks = [
            {
                "part": "sheet1",
                "data": {
                    "merge_spans": ["A1:P1", "A505:P505"],
                    "cells": {
                        "A1": _make_cell("A1", "Заголовок сметы"),
                        "A505": _make_cell("A505", "Итоговая строка 505"),
                        "JT505": _make_cell("JT505", "42.5", ctype="n"),
                        "C506": _make_cell("C506", "   "),
                    },
                    "strings": {
                        "A1": "Заголовок сметы",
                        "A505": "Итоговая строка 505",
                        "C506": "   ",
                    },
                },
            }
        ]
        s2_blocks = [
            {
                "part": "sheet2",
                "data": {"cells": {"B3": _make_cell("B3", "100", ctype="n")}},
            }
        ]
        s3_blocks = [
            {
                "part": "sheet3",
                "data": {
                    "cells": {"A2": _make_cell("A2", "Скрытый лист"), "D2": _make_cell("D2", "0", ctype="n")},
                    "strings": {"A2": "Скрытый лист"},
                },
            }
        ]
        res = {
            "parts": [
                {"part": "sheet1", "locator": {"kind": "worksheet", "name": "ЛСР 1", "visibility": "visible"}},
                {"part": "sheet2", "locator": {"kind": "worksheet", "name": "ЛСР 2", "visibility": "visible"}},
                {"part": "sheet3", "locator": {"kind": "worksheet", "name": "Служебный", "visibility": "hidden"}},
            ],
            "blocks": s1_blocks + s2_blocks + s3_blocks,
            "gaps": [],
            "end": {"op": "End", "count": 3, "proof": "a" * 64},
        }
        pages, discs = native_result_to_pages("xlsx", res)
        self.assertEqual(discs, [])
        self.assertEqual(len(pages), 3)

        t1 = pages[0]["blocks"][0]["table"]
        self.assertEqual((t1["rows"], t1["cols"]), (505, 280))
        self.assertEqual(len(t1["cells"]), 3)
        by_rc = {(c["row"], c["col"]): c for c in t1["cells"]}
        self.assertEqual(by_rc[(0, 0)]["colspan"], 16)
        self.assertEqual(by_rc[(504, 0)]["text"], "Итоговая строка 505")
        self.assertEqual(by_rc[(504, 279)]["text"], "42.5")

        t2 = pages[1]["blocks"][0]["table"]
        self.assertEqual((t2["rows"], t2["cols"]), (3, 2))
        self.assertEqual(len(t2["cells"]), 1)

        s3_blk = pages[2]["blocks"][0]
        self.assertEqual(s3_blk["visibility"], "hidden")
        self.assertEqual(s3_blk["table"]["rows"], 2)
        self.assertEqual(len(s3_blk["table"]["cells"]), 2)

    def test_reader_worker_rejects_remaining_framing_and_proof_violations(self) -> None:
        with Scratch() as tmp:
            worker_p = Path(tmp) / "fake_edge_worker.py"
            worker_p.write_text(_FAKE_WORKER_TMPL.replace("__PY__", sys.executable), encoding="utf-8")
            worker_p.chmod(worker_p.stat().st_mode | stat.S_IXUSR)
            prev = os.environ.get("FAKE_RW_EDGE_MODE")
            try:
                cases = (
                    ("non_monotonic", "reader_worker_non_monotonic_block"),
                    ("truncated_body", "reader_worker_truncated_block_body"),
                    ("bad_proof", "reader_worker_invalid_end_proof"),
                    ("trailing_frame", "reader_worker_trailing_frame_after_end"),
                )
                for mode, pattern in cases:
                    os.environ["FAKE_RW_EDGE_MODE"] = mode
                    with self.assertRaisesRegex(RuntimeError, pattern):
                        read_native_document(b"xlsx-bytes", worker_bin=worker_p)
            finally:
                if prev is None:
                    os.environ.pop("FAKE_RW_EDGE_MODE", None)
                else:
                    os.environ["FAKE_RW_EDGE_MODE"] = prev

    def test_office_overlays_deduplicates_hidden_column_duplicate_text(self) -> None:
        snap = {
            "schema": "reference-snapshot/1",
            "snapshot_id": "DEDUPE-1",
            "source_sha": "a" * 64,
            "family_id": "fam_d",
            "cohort": "validation",
            "status": "silver",
            "provenance": {"generator": "reader-worker/1"},
            "pages": [
                {
                    "page": 1,
                    "width_mpt": 595000.0,
                    "height_mpt": 842000.0,
                    "blocks": [
                        {
                            "block_id": "sheet1:table",
                            "role": "table",
                            "bbox": [0.0, 0.0, 595000.0, 842000.0],
                            "text": "S1",
                            "visibility": "visible",
                            "criticality": "critical",
                            "table": {
                                "rows": 2,
                                "cols": 241,
                                "cells": [
                                    {"row": 0, "col": 2, "text": "Разборка покрытий кровель"},
                                    {"row": 0, "col": 240, "text": "Разборка покрытий кровель"},
                                    {"row": 1, "col": 2, "text": "Монтаж обрешетки крыш"},
                                    {"row": 1, "col": 240, "text": "Монтаж обрешетки крыш"},
                                ],
                            },
                        }
                    ],
                }
            ],
        }
        # Same phrase appears on page 1 (real row 0) and page 2 (later repeat); dedupe keeps row 0 on page 1.
        pdf_spans = {
            "pages": [
                {
                    "page": 1,
                    "width_mpt": 595000.0,
                    "height_mpt": 842000.0,
                    "spans": [
                        {"text": "Разборка", "bbox": [10000.0, 40000.0, 50000.0, 52000.0]},
                        {"text": "покрытий", "bbox": [52000.0, 40000.0, 100000.0, 52000.0]},
                        {"text": "кровель", "bbox": [102000.0, 40000.0, 145000.0, 52000.0]},
                        {"text": "Монтаж", "bbox": [10000.0, 70000.0, 50000.0, 82000.0]},
                        {"text": "обрешетки", "bbox": [52000.0, 70000.0, 110000.0, 82000.0]},
                        {"text": "крыш", "bbox": [112000.0, 70000.0, 145000.0, 82000.0]},
                    ],
                },
                {
                    "page": 2,
                    "width_mpt": 595000.0,
                    "height_mpt": 842000.0,
                    "spans": [
                        {"text": "Разборка", "bbox": [10000.0, 40000.0, 50000.0, 52000.0]},
                        {"text": "покрытий", "bbox": [52000.0, 40000.0, 100000.0, 52000.0]},
                        {"text": "кровель", "bbox": [102000.0, 40000.0, 145000.0, 52000.0]},
                    ],
                },
            ]
        }
        aligned = align_snapshot_to_pdf_spans("DEDUPE-1", snap, pdf_spans)
        p1_rows = sorted(b["row"] for b in aligned["pages"][0]["boxes"] if b.get("row") is not None)
        p2_rows = sorted(b["row"] for b in aligned["pages"][1]["boxes"] if b.get("row") is not None)
        self.assertEqual(p1_rows, [0, 1])
        self.assertEqual(p2_rows, [])

    def test_real_corpus_excel_end_to_end_when_worker_present(self) -> None:
        index_p = _ROOT / "corpus/archive/index.json"
        lsr1_p = _ROOT / "corpus/unpacked/estimates/EST-XLSX-LSR-001.xlsx"
        lsr2_p = _ROOT / "corpus/unpacked/estimates/EST-XLSX-LSR-002.xlsx"
        if not (DEFAULT_WORKER_BIN.is_file() and index_p.is_file() and lsr1_p.is_file() and lsr2_p.is_file()):
            self.skipTest("reader-worker binary or unpacked corpus fixtures not present")
        by_code = {row["code"]: row for row in json.loads(index_p.read_text(encoding="utf-8"))["rows"]}

        res1 = read_native_document(lsr1_p.read_bytes())
        self.assertEqual(res1["end"]["count"], 1)
        snap1 = synthesize_native_snapshot(by_code["EST-XLSX-LSR-001"], lsr1_p, native_result=res1)
        self.assertEqual(snap1["provenance"]["discrepancies"], [])
        t1 = snap1["pages"][0]["blocks"][0]["table"]
        self.assertEqual((t1["rows"], t1["cols"]), (505, 16))
        self.assertEqual(t1["source_cols"], 278)
        self.assertTrue(t1["hidden_cols"])
        self.assertTrue(any(c["row"] == 504 for c in t1["cells"]))

        com_p = _ROOT / "corpus/unpacked/estimates/EST-XLSX-COM-001.xlsx"
        if com_p.is_file() and "EST-XLSX-COM-001" in by_code:
            res_com = read_native_document(com_p.read_bytes())
            snap_com = synthesize_native_snapshot(by_code["EST-XLSX-COM-001"], com_p, native_result=res_com)
            self.assertEqual(snap_com["provenance"]["discrepancies"], [])
            p1_blocks = {b["block_id"]: b for b in snap_com["pages"][0]["blocks"]}
            ct = p1_blocks["sheet1:table"]["table"]
            self.assertEqual(ct["cols"], 11)
            self.assertEqual(ct["hidden_cols"], [1, 2, 11, 12, 13])
            self.assertEqual(sum(b["row_count"] for b in ct["hidden_bands"]), 719)
            self.assertTrue(any("864770.52" in c["text"] for c in ct["cells"]))
            self.assertTrue(any(c["row"] == 738 for c in ct["cells"]))
            self.assertEqual(p1_blocks["sheet1:outside_print_area"]["visibility"], "hidden")
            for b in snap_com["pages"][1]["blocks"]:
                self.assertEqual(b["visibility"], "hidden")

        res2 = read_native_document(lsr2_p.read_bytes())
        self.assertEqual(res2["end"]["count"], 6)
        snap2 = synthesize_native_snapshot(by_code["EST-XLSX-LSR-002"], lsr2_p, native_result=res2)
        self.assertEqual(snap2["provenance"]["discrepancies"], [])
        self.assertEqual(len(snap2["pages"]), 6)


if __name__ == "__main__":
    unittest.main()
