"""RTF reader-worker record -> reference-snapshot/1 table & paragraph block builder."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from adapters.common.numeric import parse_decimal_strict

_DOC_A4_W_MPT = 595000
_DOC_A4_H_MPT = 842000
_DASH_ONLY_CHARS = frozenset({"-", "\u2013", "\u2014", "\u2212"})


@dataclass(frozen=True)
class RtfTablePolicy:
    """Typed tolerances for reconstructing RTF table column grids."""

    edge_tolerance_twips: int = 20


@dataclass(frozen=True)
class DelimitedTablePolicy:
    """Structural policy for lifting contiguous pipe-delimited text lines into tables."""

    delimiter: str = "|"
    min_rows: int = 2
    min_cols: int = 2
    strip_outer_delimiters: bool = True
    skip_markdown_divider_rows: bool = True


DEFAULT_DELIMITED_TABLE_POLICY = DelimitedTablePolicy()


def _parse_delimited_row(text: str, policy: DelimitedTablePolicy) -> list[str] | None:
    if not policy.delimiter or policy.delimiter not in text:
        return None
    parts = [part.strip() for part in text.split(policy.delimiter)]
    if policy.strip_outer_delimiters and len(parts) >= 2 and parts[0] == "" and parts[-1] == "":
        parts = parts[1:-1]
    return parts if len(parts) >= policy.min_cols else None


def _is_markdown_divider(cells: Sequence[str]) -> bool:
    if not cells:
        return False
    for raw in cells:
        core = raw.strip().strip(":")
        if len(core) < 2 or not all(ch in "-=" for ch in core):
            return False
    return True


def _emit_paragraph_block(
    part_id: str,
    rec: Mapping[str, Any],
    idx: int,
    p_idx: int,
    blocks: list[dict[str, Any]],
    y: int,
) -> tuple[int, int]:
    text = str(rec.get("text") or "").strip()
    if not text:
        return p_idx, y
    p_idx += 1
    is_hidden = bool(rec.get("hidden"))
    if rec.get("kind") == "header":
        role = "header"
    elif not is_hidden and not any(b["role"] != "header" for b in blocks) and len(text) <= 160:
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
    return p_idx, min(y + 18000, _DOC_A4_H_MPT - 100000)


def _flush_delimited_run(
    part_id: str,
    run: list[tuple[Mapping[str, Any], int, list[str], bool]],
    blocks: list[dict[str, Any]],
    p_idx: int,
    y: int,
    *,
    policy: DelimitedTablePolicy,
) -> tuple[int, int]:
    if not run:
        return p_idx, y
    data_rows = [item for item in run if not item[3]]
    is_hidden = bool(run[0][0].get("hidden"))
    if len(data_rows) < policy.min_rows:
        for rec, idx, _cells, _is_div in run:
            p_idx, y = _emit_paragraph_block(part_id, rec, idx, p_idx, blocks, y)
        run.clear()
        return p_idx, y

    tbl_idx = sum(1 for b in blocks if b["role"] == "table") + 1
    ncols = len(data_rows[0][2])
    cells: list[dict[str, Any]] = []
    for r_idx, (_rec, _idx, row_cells, _is_div) in enumerate(data_rows):
        for c_idx, cell_text in enumerate(row_cells):
            if not cell_text:
                continue
            entry = _finalize_cell_entry(
                {
                    "row": r_idx,
                    "col": c_idx,
                    "text": cell_text,
                    "address_ref": f"{part_id}:tbl{tbl_idx}:r{r_idx + 1}c{c_idx + 1}",
                }
            )
            cells.append(entry)
    run.clear()
    if not cells:
        return p_idx, y
    rows_n = len(data_rows)
    y1 = max(y + 12000, min(y + 80000, _DOC_A4_H_MPT - 20000))
    blocks.append(
        {
            "block_id": f"{part_id}:tbl{tbl_idx}",
            "role": "table",
            "bbox": [20000, y, _DOC_A4_W_MPT - 20000, y1],
            "text": f"table {rows_n}x{ncols}",
            "visibility": "hidden" if is_hidden else "visible",
            "criticality": "normal" if is_hidden else "critical",
            "address_ref": f"{part_id}:tbl{tbl_idx}",
            "table": {"rows": rows_n, "cols": ncols, "cells": cells},
        }
    )
    return p_idx, min(y + 90000, _DOC_A4_H_MPT - 100000)


def _snap_edges(edges: Sequence[int], tolerance: int) -> dict[int, int]:
    """Cluster near-identical RTF right_x edges within tolerance twips into canonical anchors."""
    ordered = sorted(set(edges))
    mapping: dict[int, int] = {}
    if not ordered:
        return mapping
    cluster: list[int] = [ordered[0]]
    for x in ordered[1:]:
        if x - cluster[-1] <= tolerance:
            cluster.append(x)
        else:
            canon = cluster[len(cluster) // 2]
            for val in cluster:
                mapping[val] = canon
            cluster = [x]
    canon = cluster[len(cluster) // 2]
    for val in cluster:
        mapping[val] = canon
    return mapping


def _row_edge_set(rec: Mapping[str, Any]) -> frozenset[int]:
    edges: set[int] = set()
    for cell in rec.get("table_cells") or ():
        rx = cell.get("right_x")
        if isinstance(rx, int) and rx > 0:
            edges.add(rx)
    return frozenset(edges)


def _grids_compatible(cur_edges: frozenset[int], new_edges: frozenset[int], *, tolerance: int = 20) -> bool:
    if not cur_edges or not new_edges:
        return True
    snap = _snap_edges(list(cur_edges | new_edges), tolerance)
    cur_c = {snap[x] for x in cur_edges}
    new_c = {snap[x] for x in new_edges}
    return new_c.issubset(cur_c) or cur_c.issubset(new_c)


def _split_grid_columns(
    table_rows: Sequence[Mapping[str, Any]],
    *,
    tolerance: int = 20,
) -> tuple[list[int], dict[int, int]]:
    xs: set[int] = set()
    for row in table_rows:
        xs.update(_row_edge_set(row))
    snap = _snap_edges(list(xs), tolerance)
    return sorted(set(snap.values())), snap


def _cell_span_on_grid(
    cell: Mapping[str, Any],
    col_idx: int,
    prev_x: int,
    grid_x: list[int],
    x_to_col: dict[int, int],
    edge_snap: dict[int, int],
) -> tuple[int, int, int]:
    rx = cell.get("right_x")
    if grid_x and isinstance(rx, int) and rx in edge_snap:
        canon_rx = edge_snap[rx]
        c_end = x_to_col[canon_rx]
        c_start = 0 if prev_x <= 0 or prev_x not in x_to_col else x_to_col[prev_x] + 1
        span = max(1, c_end - c_start + 1)
        return c_start, span, canon_rx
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
    *,
    policy: RtfTablePolicy = RtfTablePolicy(),
) -> tuple[int, int, list[dict[str, Any]], bool]:
    grid_x, edge_snap = _split_grid_columns(table_rows, tolerance=policy.edge_tolerance_twips)
    x_to_col = {x: idx for idx, x in enumerate(grid_x)}
    max_cols = len(grid_x) if grid_x else max((len(r.get("table_cells") or ()) for r in table_rows), default=0)

    by_rc: dict[tuple[int, int], dict[str, Any]] = {}
    vmerge_anchor: dict[int, tuple[int, int]] = {}
    hmerge_anchor: tuple[int, int] | None = None
    saw_visible = False
    saw_hidden = False

    for r_idx, row in enumerate(table_rows):
        hmerge_anchor = None
        prev_x = 0
        for ci, raw_cell in enumerate(row.get("table_cells") or ()):
            c_start, c_span, prev_x = _cell_span_on_grid(raw_cell, ci, prev_x, grid_x, x_to_col, edge_snap)
            cell_text = str(raw_cell.get("text") or "").strip()
            cell_is_hidden = bool(raw_cell.get("hidden"))
            if cell_text:
                if cell_is_hidden:
                    saw_hidden = True
                else:
                    saw_visible = True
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

    cells = [
        _finalize_cell_entry(by_rc[k])
        for k in sorted(by_rc)
        if by_rc[k].get("text") or by_rc[k].get("rowspan", 1) > 1 or by_rc[k].get("colspan", 1) > 1
    ]
    return len(table_rows), max_cols, cells, (not saw_visible and saw_hidden)


def _flush_table(
    part_id: str,
    tbl_rows: list[Mapping[str, Any]],
    blocks: list[dict[str, Any]],
    y: int,
    *,
    policy: RtfTablePolicy = RtfTablePolicy(),
) -> int:
    if not tbl_rows:
        return y
    tbl_idx = sum(1 for b in blocks if b["role"] == "table") + 1
    rows, cols, cells, all_hidden = _build_table_cells(part_id, tbl_idx, tbl_rows, policy=policy)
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
            "visibility": "hidden" if all_hidden else "visible",
            "criticality": "normal" if all_hidden else "critical",
            "address_ref": f"{part_id}:tbl{tbl_idx}",
            "table": {"rows": rows, "cols": cols, "cells": cells},
        }
    )
    return min(y + 90000, _DOC_A4_H_MPT - 100000)


def build_rtf_blocks(
    part_id: str,
    records: list[dict[str, Any]],
    *,
    policy: RtfTablePolicy = RtfTablePolicy(),
    delimited_policy: DelimitedTablePolicy = DEFAULT_DELIMITED_TABLE_POLICY,
) -> list[dict[str, Any]]:
    """Build reference-snapshot/1 table and paragraph blocks from RTF reader records."""
    blocks: list[dict[str, Any]] = []
    pending_rows: list[Mapping[str, Any]] = []
    pending_delim: list[tuple[Mapping[str, Any], int, list[str], bool]] = []
    cur_edges: frozenset[int] = frozenset()
    y = 20000
    p_idx = 0

    for idx, rec in enumerate(records, 1):
        if rec.get("kind") == "table_row":
            p_idx, y = _flush_delimited_run(part_id, pending_delim, blocks, p_idx, y, policy=delimited_policy)
            new_edges = _row_edge_set(rec)
            if (
                pending_rows
                and rec.get("irow") == 0
                and not _grids_compatible(cur_edges, new_edges, tolerance=policy.edge_tolerance_twips)
            ):
                y = _flush_table(part_id, pending_rows, blocks, y, policy=policy)
                cur_edges = frozenset()
            pending_rows.append(rec)
            cur_edges = cur_edges | new_edges
            continue

        text = str(rec.get("text") or "").strip()
        if not text:
            continue
        y = _flush_table(part_id, pending_rows, blocks, y, policy=policy)
        cur_edges = frozenset()

        parsed_cols = (
            _parse_delimited_row(text, delimited_policy)
            if rec.get("kind") != "header"
            else None
        )
        if parsed_cols is not None:
            is_div = delimited_policy.skip_markdown_divider_rows and _is_markdown_divider(parsed_cols)
            same_run = (
                bool(pending_delim)
                and bool(pending_delim[0][0].get("hidden")) == bool(rec.get("hidden"))
                and len(pending_delim[0][2]) == len(parsed_cols)
            )
            if pending_delim and not same_run:
                p_idx, y = _flush_delimited_run(part_id, pending_delim, blocks, p_idx, y, policy=delimited_policy)
            pending_delim.append((rec, idx, parsed_cols, is_div))
            continue

        p_idx, y = _flush_delimited_run(part_id, pending_delim, blocks, p_idx, y, policy=delimited_policy)
        p_idx, y = _emit_paragraph_block(part_id, rec, idx, p_idx, blocks, y)

    p_idx, y = _flush_delimited_run(part_id, pending_delim, blocks, p_idx, y, policy=delimited_policy)
    _flush_table(part_id, pending_rows, blocks, y, policy=policy)
    return blocks
