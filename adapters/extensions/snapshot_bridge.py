"""Neutral bridge converting D18 host.read snapshots into DomainDocument (zero regexes)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from adapters.extensions.base import DomainBlock, DomainDocument, NumericObservation
from adapters.extensions.structural import parse_decimal_exact


def _col_letters_to_index(cell_ref: str) -> int | None:
    letters: list[str] = []
    for ch in cell_ref:
        if ch == "$":
            continue
        if "A" <= ch <= "Z":
            letters.append(ch)
        else:
            break
    if not letters:
        return None
    col = 0
    for ch in letters:
        col = col * 26 + (ord(ch) - 64)
    return col - 1


def _cell_display_text(cell: Mapping[str, Any], strings: Mapping[str, Any]) -> str:
    key = cell.get("cell")
    if cell.get("type") == "s" and isinstance(key, str) and key in strings:
        return str(strings[key])
    cache = cell.get("cache")
    if isinstance(cache, Mapping) and cache.get("state") == "present":
        lex = cache.get("lexeme")
        if lex is not None:
            return str(lex)
    text = cell.get("text")
    return str(text) if text is not None else ""


def _extract_numbers_from_text(text: str) -> tuple[NumericObservation, ...]:
    obs: list[NumericObservation] = []
    for raw in text.split():
        cleaned = raw.strip(".,;:()[]{}")
        if not cleaned or not any(ch.isdigit() for ch in cleaned):
            continue
        val = parse_decimal_exact(cleaned)
        if val is not None:
            obs.append(NumericObservation(raw_lexeme=cleaned, value=val))
    return tuple(obs)


def _part_metadata(part: Mapping[str, Any], page: int) -> dict[str, Any]:
    return {
        "part_id": str(part.get("id", "")),
        "ordinal": int(part.get("ordinal", page - 1)),
        "sheet_name": part.get("name"),
        "visibility": part.get("visibility", "visible"),
        "format": part.get("format"),
        "state": part.get("state"),
        "reason": part.get("reason"),
    }


def _build_spreadsheet_blocks(
    part: Mapping[str, Any],
    part_items: Sequence[Mapping[str, Any]],
    page: int,
) -> list[DomainBlock]:
    meta = _part_metadata(part, page)
    vis = str(meta["visibility"])
    grid_cells: list[dict[str, Any]] = []
    max_row = 0
    max_col = 0
    first_addr: dict[str, Any] | None = None

    sorted_items = sorted(
        part_items,
        key=lambda it: int((it.get("value") or {}).get("row", 0)),
    )
    for r_idx, item in enumerate(sorted_items):
        val = item.get("value") or {}
        cells_map = val.get("cells")
        if not isinstance(cells_map, Mapping):
            continue
        strings = val.get("strings") if isinstance(val.get("strings"), Mapping) else {}
        if first_addr is None and isinstance(item.get("address"), dict):
            first_addr = dict(item["address"])
        row_has_visible = False
        for cell_key, cell_obj in cells_map.items():
            if not isinstance(cell_obj, Mapping):
                continue
            cell_vis = cell_obj.get("visibility")
            if isinstance(cell_vis, Mapping) and (cell_vis.get("row") or cell_vis.get("col")):
                continue
            col_idx = _col_letters_to_index(str(cell_key))
            if col_idx is None:
                continue
            text = _cell_display_text(cell_obj, strings).strip()
            if not text:
                continue
            row_has_visible = True
            grid_cells.append({"row": r_idx, "col": col_idx, "text": text})
            max_col = max(max_col, col_idx + 1)
        if row_has_visible:
            max_row = max(max_row, r_idx + 1)

    if not grid_cells:
        return []
    return [
        DomainBlock(
            block_id=f"{meta['part_id'] or f'p{page}'}-grid",
            page=page,
            logical_page=page,
            role="table",
            text="",
            address=first_addr,
            visibility=vis,
            table={"rows": max_row, "cols": max_col, "cells": grid_cells},
            metadata=meta,
        )
    ]


def _build_record_blocks(
    part: Mapping[str, Any],
    part_items: Sequence[Mapping[str, Any]],
    page: int,
) -> list[DomainBlock]:
    meta = _part_metadata(part, page)
    vis = str(meta["visibility"])
    blocks: list[DomainBlock] = []
    for idx, item in enumerate(part_items, 1):
        val = item.get("value") or {}
        addr = dict(item["address"]) if isinstance(item.get("address"), dict) else None
        bid = str(val.get("block_id") or (addr or {}).get("ref") or f"{meta['part_id']}-r{idx}")
        if isinstance(val.get("table"), Mapping):
            blocks.append(
                DomainBlock(
                    block_id=bid,
                    page=int(val.get("page") or page),
                    logical_page=int(val["logical_page"]) if val.get("logical_page") is not None else page,
                    role="table",
                    text=str(val.get("text", "")),
                    address=addr,
                    table=dict(val["table"]),
                    visibility=str(val.get("visibility", vis)),
                    metadata=meta,
                )
            )
            continue
        text = str(val.get("text") or "")
        if not text and isinstance(val.get("lines"), Sequence) and not isinstance(val.get("lines"), (str, bytes)):
            text = "\n".join(str(ln) for ln in val["lines"])
        if not text:
            continue
        role = str(val.get("role") or "paragraph")
        nums = (
            tuple(NumericObservation.from_mapping(n) for n in val["numbers"])
            if isinstance(val.get("numbers"), Sequence) and not isinstance(val.get("numbers"), (str, bytes))
            else _extract_numbers_from_text(text)
        )
        blocks.append(
            DomainBlock(
                block_id=bid,
                page=int(val.get("page") or page),
                logical_page=int(val["logical_page"]) if val.get("logical_page") is not None else page,
                role=role,
                text=text,
                address=addr,
                visibility=str(val.get("visibility", vis)),
                numbers=nums,
                metadata=meta,
            )
        )
    return blocks


def snapshot_to_domain_document(
    doc_id: str,
    parts: Sequence[Mapping[str, Any]],
    items: Sequence[Mapping[str, Any]],
    *,
    family_id: str = "unknown",
    cohort: str = "unknown",
    source_sha: str | None = None,
) -> DomainDocument:
    """Convert D18 host.read parts and items into a neutral DomainDocument preserving address/1 and gaps."""
    items_by_part: dict[str, list[Mapping[str, Any]]] = {}
    for item in items:
        addr = item.get("address") or {}
        pid = str(addr.get("part", ""))
        items_by_part.setdefault(pid, []).append(item)

    blocks: list[DomainBlock] = []
    ordered_parts = sorted(parts, key=lambda p: int(p.get("ordinal", 0)))
    for fallback_idx, part in enumerate(ordered_parts, 1):
        pid = str(part.get("id", ""))
        page = int(part.get("ordinal", fallback_idx - 1)) + 1
        meta = _part_metadata(part, page)
        if part.get("state") == "gap":
            blocks.append(
                DomainBlock(
                    block_id=f"{pid or f'p{page}'}-gap",
                    page=page,
                    logical_page=page,
                    role="unreadable",
                    text=str(part.get("reason") or "gap"),
                    visibility=str(meta["visibility"]),
                    metadata=meta,
                )
            )
            continue
        part_items = items_by_part.get(pid, ())
        if not part_items:
            continue
        has_sheet_cells = any(isinstance((it.get("value") or {}).get("cells"), Mapping) for it in part_items)
        if has_sheet_cells:
            blocks.extend(_build_spreadsheet_blocks(part, part_items, page))
        else:
            blocks.extend(_build_record_blocks(part, part_items, page))

    return DomainDocument(
        doc_id=doc_id,
        blocks=tuple(blocks),
        family_id=family_id,
        cohort=cohort,
        source_sha=source_sha,
    )
