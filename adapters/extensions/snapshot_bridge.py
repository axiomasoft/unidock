"""Neutral bridge converting D18 host.read snapshots into DomainDocument (zero regexes)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from adapters.extensions.base import DomainBlock, DomainDocument, NumericObservation
from adapters.extensions.snapshot_ocr import build_ocr_part_blocks, is_ocr_observation_items
from adapters.extensions.snapshot_segments import reassemble_part_items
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


def _cell_visibility(cell_obj: Mapping[str, Any], sheet_vis: str) -> tuple[str, dict[str, Any]]:
    raw_vis = cell_obj.get("visibility")
    row_hidden = bool(raw_vis.get("row")) if isinstance(raw_vis, Mapping) else False
    col_hidden = bool(raw_vis.get("col")) if isinstance(raw_vis, Mapping) else False
    sheet_hidden = sheet_vis in ("hidden", "veryHidden")
    vis_label = "hidden" if (row_hidden or col_hidden or sheet_hidden) else "visible"
    return vis_label, {"row": row_hidden, "col": col_hidden, "sheet": sheet_vis}


def _collect_spreadsheet_row_cells(
    cells_map: Mapping[str, Any],
    strings: Mapping[str, Any],
    *,
    r_idx: int,
    phys_row: int,
    row_addr: dict[str, Any] | None,
    sheet_vis: str,
    include_hidden: bool,
    grid_cells: list[dict[str, Any]],
) -> tuple[bool, bool, int]:
    row_has_kept = False
    row_hidden_any = False
    max_col = 0
    for cell_key, cell_obj in cells_map.items():
        if not isinstance(cell_obj, Mapping):
            continue
        cell_vis_str, vis_detail = _cell_visibility(cell_obj, sheet_vis)
        row_hidden_any = row_hidden_any or bool(vis_detail["row"])
        if not include_hidden and (vis_detail["row"] or vis_detail["col"]):
            continue
        col_idx = _col_letters_to_index(str(cell_key))
        if col_idx is None:
            continue
        text = _cell_display_text(cell_obj, strings).strip()
        if not text:
            continue
        cell_addr = {**row_addr, "selector": {"cell": str(cell_key)}} if row_addr is not None else None
        grid_cells.append(
            {
                "row": r_idx,
                "physical_row": phys_row,
                "col": col_idx,
                "cell": str(cell_key),
                "text": text,
                "address": cell_addr,
                "row_address": row_addr,
                "visibility": cell_vis_str,
                "visibility_detail": vis_detail,
            }
        )
        row_has_kept = True
        max_col = max(max_col, col_idx + 1)
    return row_has_kept, row_hidden_any, max_col


def _build_spreadsheet_blocks(
    part: Mapping[str, Any],
    part_items: Sequence[Mapping[str, Any]],
    page: int,
    *,
    include_hidden: bool = True,
) -> list[DomainBlock]:
    meta = _part_metadata(part, page)
    vis = str(meta["visibility"])
    grid_cells: list[dict[str, Any]] = []
    row_addresses: dict[int, dict[str, Any] | None] = {}
    row_numbers: dict[int, int] = {}
    phys_row_addresses: dict[str, dict[str, Any] | None] = {}
    row_map: list[dict[str, Any]] = []
    max_row = 0
    max_col = 0
    first_addr: dict[str, Any] | None = None

    sorted_items = sorted(part_items, key=lambda it: int((it.get("value") or {}).get("row", 0)))
    for r_idx, item in enumerate(sorted_items):
        val = item.get("value") or {}
        cells_map = val.get("cells")
        if not isinstance(cells_map, Mapping):
            continue
        raw_strings = val.get("strings")
        strings: Mapping[str, Any] = raw_strings if isinstance(raw_strings, Mapping) else {}
        raw_row = val.get("row")
        phys_row = int(raw_row) if isinstance(raw_row, int) and not isinstance(raw_row, bool) else r_idx + 1
        row_addr = dict(item["address"]) if isinstance(item.get("address"), Mapping) else None
        if first_addr is None and row_addr is not None:
            first_addr = row_addr
        kept, row_hidden_any, row_max_col = _collect_spreadsheet_row_cells(
            cells_map,
            strings,
            r_idx=r_idx,
            phys_row=phys_row,
            row_addr=row_addr,
            sheet_vis=vis,
            include_hidden=include_hidden,
            grid_cells=grid_cells,
        )
        max_col = max(max_col, row_max_col)
        if kept:
            max_row = max(max_row, r_idx + 1)
            row_addresses[r_idx] = row_addr
            row_numbers[r_idx] = phys_row
            phys_row_addresses[str(phys_row)] = row_addr
            row_map.append(
                {
                    "row": r_idx,
                    "physical_row": phys_row,
                    "address": row_addr,
                    "visibility": "hidden" if (row_hidden_any or vis in ("hidden", "veryHidden")) else "visible",
                }
            )

    if not grid_cells:
        return []
    block_meta = {**meta, "row_addresses": phys_row_addresses, "row_map": row_map}
    return [
        DomainBlock(
            block_id=f"{meta['part_id'] or f'p{page}'}-grid",
            page=page,
            logical_page=page,
            role="table",
            text="",
            address=first_addr,
            visibility=vis,
            table={
                "rows": max_row,
                "cols": max_col,
                "cells": grid_cells,
                "row_addresses": row_addresses,
                "row_numbers": row_numbers,
            },
            metadata=block_meta,
        )
    ]


def _can_extract_docx_tables(part_items: Sequence[Mapping[str, Any]]) -> bool:
    identity: tuple[Any, ...] | None = None
    seen_rows: set[int] = set()
    for item in part_items:
        addr = item.get("address")
        val = item.get("value")
        if not isinstance(addr, Mapping) or not isinstance(val, Mapping):
            return False
        rec_row = val.get("row")
        if not isinstance(rec_row, int) or isinstance(rec_row, bool) or rec_row in seen_rows:
            return False
        cur = (addr.get("space"), addr.get("rev"), addr.get("snap"), addr.get("part"))
        identity = cur if identity is None else identity
        if (
            cur != identity
            or addr.get("v") != 1
            or addr.get("selector") != {"kind": "record", "path": [str(rec_row)]}
            or addr.get("ref") != f"{addr.get('part')}-row{rec_row}"
        ):
            return False
        seen_rows.add(rec_row)
    return bool(seen_rows)


def _docx_table_block(tbl: Any, meta: dict[str, Any], page: int) -> tuple[int, DomainBlock, set[int]]:
    vis = str(meta["visibility"])
    cells: list[dict[str, Any]] = []
    row_addresses: dict[int, dict[str, Any] | None] = {}
    row_numbers: dict[int, int] = {}
    phys_row_addresses: dict[str, dict[str, Any] | None] = {}
    covered_rows: set[int] = set()
    first_addr: dict[str, Any] | None = None
    min_doc_row: int | None = None

    for r_idx, row in enumerate(tbl.rows):
        row_addr: dict[str, Any] | None = None
        phys_row = row[0].row if row else r_idx + 1
        for cell in row:
            addrs = [dict(a) for a in cell.addresses]
            c_addr = addrs[0] if addrs else None
            if row_addr is None and c_addr is not None:
                row_addr = c_addr
            if first_addr is None and c_addr is not None:
                first_addr = c_addr
            for a in addrs:
                sel_path = (a.get("selector") or {}).get("path") or ()
                if sel_path and str(sel_path[0]).isdigit():
                    rn = int(sel_path[0])
                    covered_rows.add(rn)
                    min_doc_row = rn if min_doc_row is None else min(min_doc_row, rn)
            cells.append(
                {
                    "row": r_idx,
                    "physical_row": cell.row,
                    "col": cell.column - 1,
                    "physical_col": cell.column,
                    "text": cell.text,
                    "visibility": vis,
                    "address": c_addr,
                    "addresses": addrs,
                }
            )
        row_addresses[r_idx] = row_addr
        row_numbers[r_idx] = phys_row
        phys_row_addresses[str(phys_row)] = row_addr

    block_meta = {
        **meta,
        "docx_table_index": tbl.index,
        "docx_table_path": tbl.path,
        "row_addresses": phys_row_addresses,
    }
    pid = str(meta["part_id"] or f"p{page}")
    block = DomainBlock(
        block_id=f"{pid}-tbl{tbl.index}",
        page=page,
        logical_page=page,
        role="table",
        text="",
        address=first_addr,
        visibility=vis,
        table={
            "rows": len(tbl.rows),
            "cols": tbl.column_count,
            "cells": cells,
            "row_addresses": row_addresses,
            "row_numbers": row_numbers,
        },
        metadata=block_meta,
    )
    return (min_doc_row if min_doc_row is not None else 0), block, covered_rows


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
        addr = dict(item["address"]) if isinstance(item.get("address"), Mapping) else None
        bid = str(val.get("block_id") or (addr or {}).get("ref") or f"{meta['part_id']}-r{idx}")
        item_meta = {**meta}
        if "_segment_addresses" in item:
            item_meta["segment_addresses"] = item["_segment_addresses"]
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
                    metadata=item_meta,
                )
            )
            continue
        text = str(val.get("text") or "")
        if not text and isinstance(val.get("lines"), Sequence) and not isinstance(val.get("lines"), (str, bytes)):
            text = "\n".join(str(ln) for ln in val["lines"])
        if not text:
            continue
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
                role=str(val.get("role") or "paragraph"),
                text=text,
                address=addr,
                visibility="hidden" if val.get("hidden") is True else str(val.get("visibility", vis)),
                numbers=nums,
                metadata=item_meta,
            )
        )
    return blocks


def _build_rtf_blocks(
    part: Mapping[str, Any],
    part_items: Sequence[Mapping[str, Any]],
    page: int,
) -> list[DomainBlock]:
    meta = _part_metadata(part, page)
    vis = str(meta["visibility"])
    ordered: list[tuple[int, DomainBlock]] = []
    tables_by_id: dict[Any, list[Mapping[str, Any]]] = {}
    for item in part_items:
        val = item.get("value") or {}
        if val.get("kind") == "table_row" and isinstance(val.get("table_cells"), Sequence) and not isinstance(val.get("table_cells"), (str, bytes)):
            tables_by_id.setdefault(val.get("table_id", 0), []).append(item)
        else:
            rn = int(val.get("row") or 0)
            for blk in _build_record_blocks(part, (item,), page):
                ordered.append((rn, blk))
    for tid, t_items in tables_by_id.items():
        t_items_sorted = sorted(t_items, key=lambda it: int((it.get("value") or {}).get("table_row", (it.get("value") or {}).get("row", 0))))
        cells: list[dict[str, Any]] = []
        row_addresses: dict[int, dict[str, Any] | None] = {}
        row_numbers: dict[int, int] = {}
        max_col = 0
        first_addr: dict[str, Any] | None = None
        first_order = int((t_items_sorted[0].get("value") or {}).get("row", 0))
        for r_idx, it in enumerate(t_items_sorted):
            val = it.get("value") or {}
            addr = dict(it["address"]) if isinstance(it.get("address"), Mapping) else None
            if first_addr is None and addr is not None:
                first_addr = addr
            phys_row = int(val.get("row") or r_idx + 1)
            row_addresses[r_idx] = addr
            row_numbers[r_idx] = phys_row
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
                        "row": r_idx,
                        "physical_row": phys_row,
                        "col": col_idx,
                        "text": txt,
                        "address": addr,
                        "row_address": addr,
                        "visibility": vis,
                    }
                )
        if cells:
            ordered.append(
                (
                    first_order,
                    DomainBlock(
                        block_id=f"{meta['part_id'] or f'p{page}'}-rtftbl{tid}",
                        page=page,
                        logical_page=page,
                        role="table",
                        text="",
                        address=first_addr,
                        visibility=vis,
                        table={
                            "rows": len(t_items_sorted),
                            "cols": max_col,
                            "cells": cells,
                            "row_addresses": row_addresses,
                            "row_numbers": row_numbers,
                        },
                        metadata={**meta, "table_id": tid},
                    ),
                )
            )
    ordered.sort(key=lambda pair: pair[0])
    return [blk for _, blk in ordered]


def _build_docx_blocks(
    part: Mapping[str, Any],
    part_items: Sequence[Mapping[str, Any]],
    page: int,
) -> list[DomainBlock]:
    if not _can_extract_docx_tables(part_items):
        return _build_record_blocks(part, part_items, page)
    from adapters.host.projections.docx_tables import extract_tables as extract_docx_tables

    tables = extract_docx_tables(part_items)
    if not tables:
        return _build_record_blocks(part, part_items, page)
    meta = _part_metadata(part, page)
    ordered: list[tuple[int, DomainBlock]] = []
    covered_rows: set[int] = set()
    for tbl in tables:
        order_key, blk, tbl_rows = _docx_table_block(tbl, meta, page)
        ordered.append((order_key, blk))
        covered_rows.update(tbl_rows)
    remaining = [it for it in part_items if int((it.get("value") or {}).get("row", -1)) not in covered_rows]
    for it in remaining:
        rn = int((it.get("value") or {}).get("row", 0))
        for blk in _build_record_blocks(part, (it,), page):
            ordered.append((rn, blk))
    ordered.sort(key=lambda pair: pair[0])
    return [blk for _, blk in ordered]


def _tag_gap_metadata(blocks: Sequence[DomainBlock], reason: str) -> list[DomainBlock]:
    out: list[DomainBlock] = []
    for blk in blocks:
        if blk.metadata.get("part_state") == "gap" and blk.metadata.get("part_reason") == reason:
            out.append(blk)
            continue
        out.append(
            DomainBlock(
                block_id=blk.block_id,
                page=blk.page,
                role=blk.role,
                text=blk.text,
                address=blk.address,
                table=blk.table,
                visibility=blk.visibility,
                logical_page=blk.logical_page,
                numbers=blk.numbers,
                metadata={**blk.metadata, "part_state": "gap", "part_reason": reason},
            )
        )
    return out


def _gap_block(pid: str, page: int, reason: str, meta: dict[str, Any]) -> DomainBlock:
    return DomainBlock(
        block_id=f"{pid or f'p{page}'}-gap",
        page=page,
        logical_page=page,
        role="unreadable",
        text=reason,
        visibility=str(meta["visibility"]),
        metadata={**meta, "part_state": "gap", "part_reason": reason},
    )


def snapshot_to_domain_document(
    doc_id: str,
    parts: Sequence[Mapping[str, Any]],
    items: Sequence[Mapping[str, Any]],
    *,
    family_id: str = "unknown",
    cohort: str = "unknown",
    source_sha: str | None = None,
    include_hidden: bool = True,
) -> DomainDocument:
    """Convert D18 host.read parts and items into a neutral DomainDocument preserving address/1 and gaps."""
    items_by_part: dict[str, list[Mapping[str, Any]]] = {}
    for item in items:
        addr = item.get("address") or {}
        items_by_part.setdefault(str(addr.get("part", "")), []).append(item)

    blocks: list[DomainBlock] = []
    for fallback_idx, part in enumerate(sorted(parts, key=lambda p: int(p.get("ordinal", 0))), 1):
        pid = str(part.get("id", ""))
        page = int(part.get("ordinal", fallback_idx - 1)) + 1
        meta = _part_metadata(part, page)
        is_gap = part.get("state") == "gap"
        gap_reason = str(part.get("reason") or "gap")
        raw_items = items_by_part.get(pid, ())
        if is_gap and not raw_items:
            blocks.append(_gap_block(pid, page, gap_reason, meta))
            continue
        if not raw_items:
            continue
        resolved_items, seg_gaps = reassemble_part_items(raw_items, meta, page)
        produced: list[DomainBlock] = []
        if resolved_items:
            if is_ocr_observation_items(resolved_items):
                produced.extend(build_ocr_part_blocks(part, resolved_items, page))
            elif any(
                isinstance((it.get("value") or {}).get("cells"), Mapping)
                and bool((it.get("value") or {}).get("cells"))
                for it in resolved_items
            ):
                produced.extend(_build_spreadsheet_blocks(part, resolved_items, page, include_hidden=include_hidden))
            elif meta.get("format") == "docx":
                produced.extend(_build_docx_blocks(part, resolved_items, page))
            elif meta.get("format") == "rtf" and any(
                (it.get("value") or {}).get("kind") == "table_row"
                and isinstance((it.get("value") or {}).get("table_cells"), Sequence)
                for it in resolved_items
            ):
                produced.extend(_build_rtf_blocks(part, resolved_items, page))
            else:
                produced.extend(_build_record_blocks(part, resolved_items, page))
        blocks.extend(seg_gaps)
        if is_gap:
            if produced:
                blocks.extend(_tag_gap_metadata(produced, gap_reason))
            else:
                blocks.append(_gap_block(pid, page, gap_reason, meta))
        else:
            blocks.extend(produced)

    return DomainDocument(
        doc_id=doc_id,
        blocks=tuple(blocks),
        family_id=family_id,
        cohort=cohort,
        source_sha=source_sha,
    )
