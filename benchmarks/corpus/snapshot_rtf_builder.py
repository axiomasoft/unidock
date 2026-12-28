"""RTF reader-worker record -> reference-snapshot/1 table & paragraph block builder."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from adapters.common.numeric import parse_decimal_strict

_DOC_A4_W_MPT = 595000
_DOC_A4_H_MPT = 842000
_DASH_ONLY_CHARS = frozenset({"-", "\u2013", "\u2014", "\u2212"})


def _row_edge_set(rec: Mapping[str, Any]) -> frozenset[int]:
    edges: set[int] = set()
    for cell in rec.get("table_cells") or ():
        rx = cell.get("right_x")
        if isinstance(rx, int) and rx > 0:
            edges.add(rx)
    return frozenset(edges)


def _grids_compatible(cur_edges: frozenset[int], new_edges: frozenset[int]) -> bool:
    if not cur_edges or not new_edges:
        return True
    return new_edges.issubset(cur_edges) or cur_edges.issubset(new_edges)


def _split_grid_columns(table_rows: Sequence[Mapping[str, Any]]) -> list[int]:
    xs: set[int] = set()
    for row in table_rows:
        xs.update(_row_edge_set(row))
    return sorted(xs)


def _cell_span_on_grid(
    cell: Mapping[str, Any],
    col_idx: int,
    prev_x: int,
    grid_x: list[int],
    x_to_col: dict[int, int],
) -> tuple[int, int, int]:
    rx = cell.get("right_x")
    if grid_x and isinstance(rx, int) and rx in x_to_col:
        c_end = x_to_col[rx]
        c_start = 0 if prev_x <= 0 or prev_x not in x_to_col else x_to_col[prev_x] + 1
        span = max(1, c_end - c_start + 1)
        return c_start, span, rx
    return col_idx, 1, prev_x


def _append_merged_text(target: dict[str, Any], extra: str) -> None:
    if not extra:
        return
    base = str(target.get("text") or "")
    target["text"] = f"{base}\n{extra}".strip() if base else extra


def _finalize_cell_entry(entry: dict[str, Any]) -> dict[str, Any]:
    text = str(entry.get("text") or "").strip()
    entry["text"] = text
    if not text:
        entry["value_state"] = "empty"
        return entry
    compact = "".join(text.split())
    if compact and all(ch in _DASH_ONLY_CHARS for ch in compact):
        entry["value_state"] = "absent"
        return entry
    dec = parse_decimal_strict(text, reject_ambiguous_three_digit=False)
    entry["value_state"] = "zero" if (dec is not None and dec == 0) else "present"
    if dec is not None:
        entry["critical"] = True
    return entry


def _build_table_cells(
    part_id: str,
    tbl_idx: int,
    table_rows: Sequence[Mapping[str, Any]],
) -> tuple[int, int, list[dict[str, Any]]]:
    grid_x = _split_grid_columns(table_rows)
    x_to_col = {x: idx for idx, x in enumerate(grid_x)}
    max_cols = len(grid_x) if grid_x else max((len(r.get("table_cells") or ()) for r in table_rows), default=0)

    by_rc: dict[tuple[int, int], dict[str, Any]] = {}
    vmerge_anchor: dict[int, tuple[int, int]] = {}
    hmerge_anchor: tuple[int, int] | None = None

    for r_idx, row in enumerate(table_rows):
        hmerge_anchor = None
        prev_x = 0
        for ci, raw_cell in enumerate(row.get("table_cells") or ()):
            c_start, c_span, prev_x = _cell_span_on_grid(raw_cell, ci, prev_x, grid_x, x_to_col)
            cell_text = str(raw_cell.get("text") or "").strip()
            vm = raw_cell.get("vmerge")
            hm = raw_cell.get("hmerge")

            if hm == "continue" and hmerge_anchor is not None:
                anchor = by_rc[hmerge_anchor]
                anchor["colspan"] = int(anchor.get("colspan", 1)) + c_span
                _append_merged_text(anchor, cell_text)
                continue

            if vm == "continue" and c_start in vmerge_anchor:
                anchor = by_rc[vmerge_anchor[c_start]]
                anchor["rowspan"] = max(int(anchor.get("rowspan", 1)), r_idx - anchor["row"] + 1)
                _append_merged_text(anchor, cell_text)
                continue

            entry: dict[str, Any] = {
                "row": r_idx,
                "col": c_start,
                "text": cell_text,
                "address_ref": f"{part_id}:tbl{tbl_idx}:r{r_idx + 1}c{c_start + 1}",
            }
            if c_span > 1:
                entry["colspan"] = c_span
            if hm == "start":
                hmerge_anchor = (r_idx, c_start)
            if vm == "start":
                vmerge_anchor[c_start] = (r_idx, c_start)
            else:
                vmerge_anchor.pop(c_start, None)

            by_rc[(r_idx, c_start)] = entry
            if c_start + c_span > max_cols:
                max_cols = c_start + c_span

    cells = [_finalize_cell_entry(by_rc[k]) for k in sorted(by_rc) if by_rc[k].get("text") or by_rc[k].get("rowspan", 1) > 1 or by_rc[k].get("colspan", 1) > 1]
    return len(table_rows), max_cols, cells


def _flush_table(
    part_id: str,
    tbl_rows: list[Mapping[str, Any]],
    blocks: list[dict[str, Any]],
    y: int,
) -> int:
    if not tbl_rows:
        return y
    tbl_idx = sum(1 for b in blocks if b["role"] == "table") + 1
    rows, cols, cells = _build_table_cells(part_id, tbl_idx, tbl_rows)
    tbl_rows.clear()
    if not cells:
        return y
    y1 = max(y + 12000, min(y + 80000, _DOC_A4_H_MPT - 20000))
    blocks.append(
        {
            "block_id": f"{part_id}:tbl{tbl_idx}",
            "role": "table",
            "bbox": [20000, y, _DOC_A4_W_MPT - 20000, y1],
            "text": f"table {rows}x{cols}",
            "visibility": "visible",
            "criticality": "critical",
            "address_ref": f"{part_id}:tbl{tbl_idx}",
            "table": {"rows": rows, "cols": cols, "cells": cells},
        }
    )
    return min(y + 90000, _DOC_A4_H_MPT - 100000)


def build_rtf_blocks(part_id: str, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build reference-snapshot/1 table and paragraph blocks from RTF reader records."""
    blocks: list[dict[str, Any]] = []
    pending_rows: list[Mapping[str, Any]] = []
    cur_edges: frozenset[int] = frozenset()
    y = 20000
    p_idx = 0

    for idx, rec in enumerate(records, 1):
        if rec.get("kind") == "table_row":
            new_edges = _row_edge_set(rec)
            if pending_rows and rec.get("irow") == 0 and not _grids_compatible(cur_edges, new_edges):
                y = _flush_table(part_id, pending_rows, blocks, y)
                cur_edges = frozenset()
            pending_rows.append(rec)
            cur_edges = cur_edges | new_edges
            continue

        text = str(rec.get("text") or "").strip()
        if not text:
            continue
        y = _flush_table(part_id, pending_rows, blocks, y)
        cur_edges = frozenset()
        p_idx += 1
        is_hidden = bool(rec.get("hidden"))
        if rec.get("kind") == "header":
            role = "header"
        elif (
            not is_hidden
            and not any(b["role"] != "header" for b in blocks)
            and len(text) <= 160
        ):
            role = "title"
        else:
            role = "paragraph"
        blocks.append(
            {
                "block_id": f"{part_id}:p{p_idx}",
                "role": role,
                "bbox": [20000, y, _DOC_A4_W_MPT - 20000, y + 14000],
                "text": text,
                "visibility": "hidden" if is_hidden else "visible",
                "criticality": "critical"
                if (not is_hidden and parse_decimal_strict(text, reject_ambiguous_three_digit=False) is not None)
                else "normal",
                "address_ref": f"{part_id}:row{rec.get('row', idx)}",
            }
        )
        y = min(y + 18000, _DOC_A4_H_MPT - 100000)

    _flush_table(part_id, pending_rows, blocks, y)
    return blocks
