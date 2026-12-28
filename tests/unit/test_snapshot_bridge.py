"""Unit tests for all 4 snapshot_bridge fixes (zero regex inside adapters/extensions/)."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import unittest
from pathlib import Path

from adapters.extensions import snapshot_to_domain_document

ROOT = Path(__file__).resolve().parents[2]


def _addr(part: str, ref: str, *, kind: str = "record", path: list[str] | None = None) -> dict:
    return {
        "v": 1,
        "space": "sp1",
        "rev": "rev1",
        "snap": "sn1",
        "part": part,
        "ref": ref,
        "selector": {"kind": kind, "path": path if path is not None else [ref]},
    }


def _make_segments(part: str, row: int, payload: dict, *, chunk_bytes: int = 300_000) -> list[dict]:
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()
    # Split on UTF-8 character boundaries so every fragment is valid UTF-8.
    text = encoded.decode("utf-8")
    segs: list[dict] = []
    offset = 0
    pos = 0
    seg_idx = 0
    while pos < len(text):
        end_pos = min(len(text), pos + chunk_bytes)
        frag = text[pos:end_pos]
        frag_len = len(frag.encode("utf-8"))
        ref = f"{part}-row{row}" if seg_idx == 0 else f"{part}-row{row}-s{seg_idx}"
        segs.append(
            {
                "address": _addr(part, ref, kind="segment", path=[str(row), str(seg_idx)]),
                "value": {
                    "row": row,
                    "segment": seg_idx,
                    "record": digest,
                    "range": [offset, offset + frag_len],
                    "fragment": frag,
                    "last": end_pos == len(text),
                },
            }
        )
        offset += frag_len
        pos = end_pos
        seg_idx += 1
    return segs


class SnapshotBridgeTests(unittest.TestCase):
    def test_preserves_row_addresses_physical_rows_and_hidden_visibility(self) -> None:
        parts = [
            {"id": "sheet1", "ordinal": 0, "state": "stored", "name": "Data", "visibility": "visible", "format": "xlsx"}
        ]
        items = [
            {
                "address": _addr("sheet1", "row2", path=["2"]),
                "value": {
                    "row": 2,
                    "strings": {"A2": "Header"},
                    "cells": {
                        "A2": {"cell": "A2", "type": "s", "visibility": {"row": False, "col": False}},
                        "B2": {
                            "cell": "B2",
                            "type": "n",
                            "cache": {"state": "present", "lexeme": "10.5"},
                            "visibility": {"row": False, "col": True},
                        },
                    },
                },
            },
            {
                "address": _addr("sheet1", "row10", path=["10"]),
                "value": {
                    "row": 10,
                    "cells": {
                        "A10": {
                            "cell": "A10",
                            "type": "n",
                            "cache": {"state": "present", "lexeme": "42"},
                            "visibility": {"row": True, "col": False},
                        },
                    },
                },
            },
        ]
        doc = snapshot_to_domain_document("d_sparse", parts, items)
        self.assertEqual(len(doc.blocks), 1)
        tbl_blk = doc.blocks[0]
        self.assertEqual(tbl_blk.table["row_numbers"], {0: 2, 1: 10})
        self.assertEqual(tbl_blk.table["row_addresses"][0]["ref"], "row2")
        self.assertEqual(tbl_blk.table["row_addresses"][1]["ref"], "row10")
        self.assertEqual(tbl_blk.metadata["row_addresses"]["10"]["ref"], "row10")

        by_cell = {c["cell"]: c for c in tbl_blk.table["cells"]}
        self.assertEqual(set(by_cell), {"A2", "B2", "A10"})
        self.assertEqual(by_cell["A2"]["physical_row"], 2)
        self.assertEqual(by_cell["A2"]["visibility"], "visible")
        self.assertEqual(by_cell["A2"]["address"]["selector"], {"cell": "A2"})
        self.assertEqual(by_cell["B2"]["visibility"], "hidden")
        self.assertTrue(by_cell["B2"]["visibility_detail"]["col"])
        self.assertEqual(by_cell["A10"]["physical_row"], 10)
        self.assertEqual(by_cell["A10"]["visibility"], "hidden")
        self.assertTrue(by_cell["A10"]["visibility_detail"]["row"])

        # Opt-out filter still works explicitly.
        doc_vis = snapshot_to_domain_document("d_vis", parts, items, include_hidden=False)
        self.assertEqual([c["cell"] for c in doc_vis.blocks[0].table["cells"]], ["A2"])

    def test_reassembles_segments_over_1_mib_and_fails_closed_on_corrupt_tail(self) -> None:
        long_text = "x" * 1_100_000
        parts = [
            {"id": "sheet1", "ordinal": 0, "state": "stored", "name": "Big", "visibility": "visible", "format": "xlsx"}
        ]
        row_payload = {
            "row": 5,
            "strings": {"A5": long_text},
            "cells": {"A5": {"cell": "A5", "type": "s", "visibility": {"row": False, "col": False}}},
        }
        segs = _make_segments("sheet1", 5, row_payload, chunk_bytes=300_000)
        self.assertGreaterEqual(len(segs), 4)
        doc = snapshot_to_domain_document("d_seg", parts, segs)
        self.assertEqual(len(doc.blocks), 1)
        cell = doc.blocks[0].table["cells"][0]
        self.assertEqual(cell["physical_row"], 5)
        self.assertEqual(len(cell["text"]), 1_100_000)
        self.assertEqual(cell["row_address"]["ref"], "sheet1-row5")

        # Incomplete segment sequence emits explicit unreadable gap block (fail-closed).
        incomplete_doc = snapshot_to_domain_document("d_inc", parts, segs[:-1])
        self.assertEqual(len(incomplete_doc.blocks), 1)
        self.assertEqual(incomplete_doc.blocks[0].role, "unreadable")
        self.assertEqual(incomplete_doc.blocks[0].text, "incomplete_segment")

        # Tampered SHA fails closed into corrupt_segment gap block.
        bad_segs = [dict(s, value=dict(s["value"], record="0" * 64)) for s in segs]
        bad_doc = snapshot_to_domain_document("d_bad", parts, bad_segs)
        self.assertEqual(len(bad_doc.blocks), 1)
        self.assertEqual(bad_doc.blocks[0].role, "unreadable")
        self.assertEqual(bad_doc.blocks[0].text, "corrupt_segment")

    def test_reconstructs_docx_tables_interleaved_with_paragraphs(self) -> None:
        parts = [
            {"id": "part1", "ordinal": 0, "state": "stored", "name": "Doc", "visibility": "visible", "format": "docx"}
        ]

        def rec(row: int, path: str, text: str, tag: str = "t") -> dict:
            return {
                "address": _addr("part1", f"part1-row{row}", path=[str(row)]),
                "value": {"row": row, "tag": tag, "path": path, "text": text},
            }

        items = [
            rec(1, "/document[1]/body[1]/p[1]/r[1]/t[1]", "Intro paragraph"),
            rec(2, "/document[1]/body[1]/tbl[1]/tr[1]/tc[1]/p[1]/r[1]/t[1]", "ColA"),
            rec(3, "/document[1]/body[1]/tbl[1]/tr[1]/tc[2]/p[1]/r[1]/t[1]", "ColB"),
            rec(4, "/document[1]/body[1]/tbl[1]/tr[2]/tc[1]/p[1]/r[1]/t[1]", "1"),
            rec(5, "/document[1]/body[1]/tbl[1]/tr[2]/tc[2]/p[1]/r[1]/t[1]", "250.00"),
            rec(6, "/document[1]/body[1]/p[2]/r[1]/t[1]", "Outro paragraph"),
        ]
        doc = snapshot_to_domain_document("d_docx", parts, items)
        self.assertEqual([b.role for b in doc.blocks], ["paragraph", "table", "paragraph"])
        self.assertEqual(doc.blocks[0].text, "Intro paragraph")
        tbl = doc.blocks[1].table
        self.assertEqual((tbl["rows"], tbl["cols"]), (2, 2))
        self.assertEqual([c["text"] for c in tbl["cells"]], ["ColA", "ColB", "1", "250.00"])
        self.assertEqual(tbl["cells"][3]["physical_row"], 2)
        self.assertEqual(tbl["cells"][3]["physical_col"], 2)
        self.assertEqual(tbl["cells"][3]["addresses"][0]["ref"], "part1-row5")
        self.assertEqual(doc.blocks[2].text, "Outro paragraph")

    def test_snapshot_bridge_passes_extensions_regex_audithook(self) -> None:
        probe = r"""
import pathlib, sys
root = pathlib.Path(".").resolve()
ext_roots = (str(root / "extensions") + "/", str(root / "adapters" / "extensions") + "/")
banned = {"re", "regex", "sre_compile", "sre_parse", "fnmatch", "lark", "spacy"}
def _hook(event, args):
    if event != "import" or not args:
        return
    mod = str(args[0]).split(".")[0]
    if mod not in banned:
        return
    frame = sys._getframe(1)
    while frame is not None and (
        frame.f_code.co_filename.startswith("<frozen importlib")
        or frame.f_code.co_filename.endswith("/importlib/__init__.py")
    ):
        frame = frame.f_back
    if frame is not None and frame.f_code.co_filename.startswith(ext_roots):
        raise PermissionError(f"blocked_hidden_regex:{mod}:{frame.f_code.co_filename}")
sys.addaudithook(_hook)
from adapters.extensions import snapshot_to_domain_document
parts = [{"id": "part1", "ordinal": 0, "state": "stored", "name": "Doc", "visibility": "visible", "format": "docx"}]
items = [{
    "address": {"v": 1, "space": "sp", "rev": "r", "snap": "s", "part": "part1", "ref": "part1-row1", "selector": {"kind": "record", "path": ["1"]}},
    "value": {"row": 1, "tag": "t", "path": "/document[1]/body[1]/tbl[1]/tr[1]/tc[1]/p[1]/r[1]/t[1]", "text": "ok"},
}]
doc = snapshot_to_domain_document("d", parts, items)
assert doc.blocks[0].role == "table"
print("BRIDGE_AUDIT_OK")
"""
        res = subprocess.run(  # noqa: S603
            [sys.executable, "-B", "-c", probe], cwd=str(ROOT), capture_output=True, text=True, timeout=30
        )
        self.assertEqual(res.returncode, 0, f"stdout={res.stdout}\nstderr={res.stderr}")
        self.assertIn("BRIDGE_AUDIT_OK", res.stdout)


if __name__ == "__main__":
    unittest.main()
