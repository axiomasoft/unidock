"""Neutral RTF table and record projection helper for D18 snapshots (zero regexes)."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from adapters.extensions.base import DomainBlock

PartMetadataFn = Callable[[Mapping[str, Any], int], dict[str, Any]]
RecordBlocksFn = Callable[[Mapping[str, Any], Sequence[Mapping[str, Any]], int], list[DomainBlock]]


def is_rtf_table_row_item(value: Mapping[str, Any]) -> bool:
    """Return True when an item value represents an RTF table row with cell entries."""
    table_cells = value.get("table_cells")
    return (
        value.get("kind") == "table_row"
        and isinstance(table_cells, Sequence)
        and not isinstance(table_cells, (str, bytes))
    )


def _extract_rtf_row_cells(
    item: Mapping[str, Any],
    row_index: int,
    visibility: str,
) -> tuple[int, dict[str, Any] | None, int, list[dict[str, Any]]]:
    val = item.get("value") or {}
    raw_addr = item.get("address")
    addr = dict(raw_addr) if isinstance(raw_addr, Mapping) else None
    phys_row = int(val.get("row") or row_index + 1)
    max_col = 0
    cells: list[dict[str, Any]] = []
    for c_pos, tc in enumerate(val.get("table_cells") or ()):
        if not isinstance(tc, Mapping):
            continue
        col_idx = int(tc.get("col", c_pos))
        txt = str(tc.get("text") or "").strip()
        max_col = max(max_col, col_idx + 1)
        if not txt:
            continue
        cells.append(
            {
                "row": row_index,
                "physical_row": phys_row,
                "col": col_idx,
                "text": txt,
                "address": addr,
                "row_address": addr,
                "visibility": visibility,
            }
        )
    return phys_row, addr, max_col, cells


def _build_rtf_table_block(
    tid: Any,
    table_items: Sequence[Mapping[str, Any]],
    meta: Mapping[str, Any],
    page: int,
) -> tuple[int, DomainBlock] | None:
    vis = str(meta["visibility"])
    sorted_items = sorted(
        table_items,
        key=lambda it: int((it.get("value") or {}).get("table_row", (it.get("value") or {}).get("row", 0))),
    )
    cells: list[dict[str, Any]] = []
    row_addresses: dict[int, dict[str, Any] | None] = {}
    row_numbers: dict[int, int] = {}
    max_col = 0
    first_addr: dict[str, Any] | None = None
    first_order = int((sorted_items[0].get("value") or {}).get("row", 0))

    for r_idx, it in enumerate(sorted_items):
        phys_row, addr, row_max_col, row_cells = _extract_rtf_row_cells(it, r_idx, vis)
        if first_addr is None and addr is not None:
            first_addr = addr
        row_addresses[r_idx] = addr
        row_numbers[r_idx] = phys_row
        max_col = max(max_col, row_max_col)
        cells.extend(row_cells)

    if not cells:
        return None
    block = DomainBlock(
        block_id=f"{meta['part_id'] or f'p{page}'}-rtftbl{tid}",
        page=page,
        logical_page=page,
        role="table",
        text="",
        address=first_addr,
        visibility=vis,
        table={
            "rows": len(sorted_items),
            "cols": max_col,
            "cells": cells,
            "row_addresses": row_addresses,
            "row_numbers": row_numbers,
        },
        metadata={**meta, "table_id": tid},
    )
    return first_order, block


def build_rtf_blocks(
    part: Mapping[str, Any],
    part_items: Sequence[Mapping[str, Any]],
    page: int,
    *,
    part_metadata: PartMetadataFn,
    build_record_blocks: RecordBlocksFn,
) -> list[DomainBlock]:
    """Convert RTF part items into ordered table and record DomainBlocks."""
    meta = part_metadata(part, page)
    ordered: list[tuple[int, DomainBlock]] = []
    tables_by_id: dict[Any, list[Mapping[str, Any]]] = {}
    for item in part_items:
        val = item.get("value") or {}
        if is_rtf_table_row_item(val):
            tables_by_id.setdefault(val.get("table_id", 0), []).append(item)
        else:
            rn = int(val.get("row") or 0)
            for blk in build_record_blocks(part, (item,), page):
                ordered.append((rn, blk))
    for tid, t_items in tables_by_id.items():
        built = _build_rtf_table_block(tid, t_items, meta, page)
        if built is not None:
            ordered.append(built)
    ordered.sort(key=lambda pair: pair[0])
    return [blk for _, blk in ordered]
