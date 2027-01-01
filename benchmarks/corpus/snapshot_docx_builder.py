"""DOCX reader-worker record -> reference-snapshot/1 block builder (merges, paragraphs, hidden, roles)."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from adapters.common.numeric import parse_decimal_strict

_DOC_A4_W_MPT = 595000
_DOC_A4_H_MPT = 842000
_DOCX_TBL_CELL_RE = re.compile(r"^(.*/tbl\[(\d+)\])/tr\[(\d+)\]/tc\[(\d+)\](?:/p\[(\d+)\])?(?:/.*)?$")
_DOCX_PARA_RE = re.compile(r"^(.*/p\[\d+\])(?:/.*)?$")


def _docx_part_role(part_path: str) -> str:
    low = part_path.lower()
    if "header" in low or "footer" in low:
        return "header"
    if "footnote" in low or "endnote" in low or "comment" in low:
        return "footnote"
    return "paragraph"


def _parse_positive_int(raw: Any, default: int = 1) -> int:
    try:
        val = int(str(raw).strip())
        return val if val >= 1 else default
    except (TypeError, ValueError):
        return default


@dataclass
class _RawDocxCell:
    grid_span: int = 1
    vmerge: str | None = None
    para_order: list[str] = field(default_factory=list)
    para_chunks: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
    has_visible: bool = False
    has_hidden: bool = False

    def push_text(self, para_key: str, text: str, *, hidden: bool) -> None:
        if para_key not in self.para_chunks:
            self.para_order.append(para_key)
        self.para_chunks[para_key].append(text)
        if text.strip():
            if hidden:
                self.has_hidden = True
            else:
                self.has_visible = True

    def joined_text(self) -> str:
        lines = ["".join(self.para_chunks[k]).strip() for k in self.para_order]
        return "\n".join(line for line in lines if line).strip()

    def is_hidden(self) -> bool:
        return not self.has_visible and self.has_hidden


@dataclass
class _RawDocxPara:
    chunks: list[str] = field(default_factory=list)
    has_visible: bool = False
    has_hidden: bool = False

    def push_text(self, text: str, *, hidden: bool) -> None:
        self.chunks.append(text)
        if text.strip():
            if hidden:
                self.has_hidden = True
            else:
                self.has_visible = True

    def joined_text(self) -> str:
        return "".join(self.chunks).strip()

    def is_hidden(self) -> bool:
        return not self.has_visible and self.has_hidden


def _append_merged_cell_text(target: dict[str, Any], extra: str) -> None:
    if not extra:
        return
    base = str(target.get("text") or "")
    target["text"] = f"{base}\n{extra}".strip() if base else extra


def _record_cell_tag(
    cell: _RawDocxCell, tag: str, attrs: Mapping[str, Any], text: str, para_key: str, hidden: bool
) -> None:
    if tag == "t" and text:
        cell.push_text(para_key, text, hidden=hidden)
    elif tag == "tab":
        cell.push_text(para_key, "\t", hidden=hidden)
    elif tag == "br":
        cell.push_text(para_key, "\n", hidden=hidden)
    elif tag == "gridSpan":
        cell.grid_span = _parse_positive_int(attrs.get("w:val"), 1)
    elif tag == "vMerge":
        val = str(attrs.get("w:val") or "continue").strip().lower()
        cell.vmerge = "restart" if val == "restart" else "continue"


def _finalize_docx_table_cell(entry: dict[str, Any]) -> dict[str, Any]:
    text = str(entry.get("text") or "").strip()
    entry["text"] = text
    val_dec = parse_decimal_strict(text, reject_ambiguous_three_digit=False)
    if not text:
        entry["value_state"] = "empty"
    elif val_dec is not None and val_dec == 0:
        entry["value_state"] = "zero"
        entry["critical"] = True
    else:
        entry["value_state"] = "present"
        if val_dec is not None:
            entry["critical"] = True
    return entry


def _build_docx_table(
    part_id: str,
    tbl_key: str,
    tbl_idx: int,
    rows_map: dict[int, dict[int, _RawDocxCell]],
) -> tuple[int, int, list[dict[str, Any]]]:
    by_rc: dict[tuple[int, int], dict[str, Any]] = {}
    vmerge_anchor: dict[int, tuple[int, int]] = {}
    max_cols = 0
    row_indices = sorted(rows_map)
    total_rows = len(row_indices)

    for out_r, src_r in enumerate(row_indices):
        col_cursor = 0
        row_cells = rows_map[src_r]
        for src_c in sorted(row_cells):
            cell = row_cells[src_c]
            c_start = col_cursor
            c_span = max(1, cell.grid_span)
            col_cursor += c_span
            max_cols = max(max_cols, col_cursor)
            text = cell.joined_text()

            if cell.vmerge == "continue" and c_start in vmerge_anchor:
                anchor = by_rc[vmerge_anchor[c_start]]
                anchor["rowspan"] = max(int(anchor.get("rowspan", 1)), out_r - anchor["row"] + 1)
                _append_merged_cell_text(anchor, text)
                continue

            entry: dict[str, Any] = {
                "row": out_r,
                "col": c_start,
                "text": text,
                "address_ref": f"{part_id}:{tbl_key}:r{src_r + 1}c{src_c + 1}",
            }
            if c_span > 1:
                entry["colspan"] = c_span
            if cell.vmerge == "restart":
                vmerge_anchor[c_start] = (out_r, c_start)
            else:
                vmerge_anchor.pop(c_start, None)
            by_rc[(out_r, c_start)] = entry

    cells = [
        _finalize_docx_table_cell(by_rc[rc])
        for rc in sorted(by_rc)
        if by_rc[rc].get("text") or by_rc[rc].get("rowspan", 1) > 1 or by_rc[rc].get("colspan", 1) > 1
    ]
    return total_rows, max_cols, cells


def _collect_docx_elements(
    records: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, _RawDocxPara], dict[str, dict[int, dict[int, _RawDocxCell]]], list[tuple[str, str]]]:
    para_map: dict[str, _RawDocxPara] = defaultdict(_RawDocxPara)
    tables: dict[str, dict[int, dict[int, _RawDocxCell]]] = defaultdict(lambda: defaultdict(dict))
    seen_elements: list[tuple[str, str]] = []

    for rec in records:
        path = str(rec.get("path") or "")
        if not path:
            continue
        tag = str(rec.get("tag") or "")
        text = str(rec.get("text") or "")
        attrs = rec.get("attributes")
        if not isinstance(attrs, Mapping):
            attrs = {}
        hidden = bool(rec.get("hidden"))
        tm = _DOCX_TBL_CELL_RE.match(path)
        if tm:
            t_key, _t_idx, tr_s, tc_s, p_s = tm.groups()
            if t_key not in tables:
                seen_elements.append(("table", t_key))
            r_idx, c_idx = int(tr_s) - 1, int(tc_s) - 1
            cell = tables[t_key][r_idx].setdefault(c_idx, _RawDocxCell())
            _record_cell_tag(cell, tag, attrs, text, p_s or "0", hidden)
            continue
        pm = _DOCX_PARA_RE.match(path)
        if pm:
            p_key = pm.group(1)
            if p_key not in para_map:
                seen_elements.append(("para", p_key))
            _record_para_tag(para_map[p_key], tag, text, hidden)
        elif text.strip():
            key = f"other:{len(seen_elements)}"
            para_map[key].push_text(text, hidden=hidden)
            seen_elements.append(("para", key))
    return para_map, tables, seen_elements


def _record_para_tag(para: _RawDocxPara, tag: str, text: str, hidden: bool) -> None:
    if tag == "t" and text:
        para.push_text(text, hidden=hidden)
    elif tag == "tab":
        para.push_text("\t", hidden=hidden)
    elif tag == "br":
        para.push_text("\n", hidden=hidden)


def _emit_docx_para(
    part_id: str,
    key: str,
    p_obj: _RawDocxPara,
    blocks: list[dict[str, Any]],
    default_role: str,
    y: int,
) -> int:
    joined = p_obj.joined_text()
    if not joined:
        return y
    is_hidden = p_obj.is_hidden()
    if default_role != "paragraph":
        role = default_role
    elif not is_hidden and not blocks and len(joined) <= 160:
        role = "title"
    else:
        role = "paragraph"
    blocks.append(
        {
            "block_id": f"{part_id}:p{len(blocks) + 1}",
            "role": role,
            "bbox": [20000, y, _DOC_A4_W_MPT - 20000, y + 14000],
            "text": joined,
            "visibility": "hidden" if is_hidden else "visible",
            "criticality": "normal",
            "address_ref": f"{part_id}:{key}",
        }
    )
    return min(y + 18000, _DOC_A4_H_MPT - 100000)


def _emit_docx_table(
    part_id: str,
    key: str,
    rows_map: dict[int, dict[int, _RawDocxCell]],
    blocks: list[dict[str, Any]],
    y: int,
) -> int:
    if not rows_map:
        return y
    t_rows, t_cols, cells = _build_docx_table(part_id, key, len(blocks) + 1, rows_map)
    if not cells:
        return y
    y1 = max(y + 10000, min(y + 80000, _DOC_A4_H_MPT - 20000))
    blocks.append(
        {
            "block_id": f"{part_id}:tbl{len(blocks) + 1}",
            "role": "table",
            "bbox": [20000, y, _DOC_A4_W_MPT - 20000, y1],
            "text": f"table {t_rows}x{t_cols}",
            "visibility": "visible",
            "criticality": "critical",
            "address_ref": f"{part_id}:{key}",
            "table": {"rows": t_rows, "cols": t_cols, "cells": cells},
        }
    )
    return min(y + 90000, _DOC_A4_H_MPT - 100000)


def build_docx_blocks(
    part_id: str,
    records: Sequence[Mapping[str, Any]],
    *,
    part_path: str = "",
) -> list[dict[str, Any]]:
    """Build reference-snapshot/1 blocks from DOCX XML records preserving spans, paragraphs, and roles."""
    para_map, tables, seen_elements = _collect_docx_elements(records)
    default_role = _docx_part_role(part_path)
    blocks: list[dict[str, Any]] = []
    y = 20000
    for kind, key in seen_elements:
        if kind == "para":
            y = _emit_docx_para(part_id, key, para_map[key], blocks, default_role, y)
        else:
            y = _emit_docx_table(part_id, key, tables[key], blocks, y)
    return blocks
