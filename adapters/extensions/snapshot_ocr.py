"""Lossless projection of OCR observation parts (`ocr/1`, `ocr/2`) into DomainBlock lists.

Zero regex imports; preserves `address/1`, conflicts, secondary readings, seals, and non-table text.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from adapters.extensions.base import DomainBlock, NumericObservation
from adapters.extensions.structural import parse_decimal_exact
from adapters.host.projections.tables import Table

OCR_PROFILE_ORDER: tuple[str, ...] = ("cell_line", "cell_block", "prepared", "ocr")


def is_ocr_observation_items(items: Sequence[Mapping[str, Any]]) -> bool:
    """Return True when any item contains an OCR observation record."""
    return any(isinstance((it.get("value") or {}).get("observation"), Mapping) for it in items)


def _extract_numbers(text: str) -> tuple[NumericObservation, ...]:
    obs: list[NumericObservation] = []
    for raw in text.split():
        cleaned = raw.strip(".,;:()[]{}")
        if not cleaned or not any(ch.isdigit() for ch in cleaned):
            continue
        val = parse_decimal_exact(cleaned)
        if val is not None:
            obs.append(NumericObservation(raw_lexeme=cleaned, value=val))
    return tuple(obs)


def _part_meta(part: Mapping[str, Any], page: int) -> dict[str, Any]:
    return {
        "part_id": str(part.get("id", "")),
        "ordinal": int(part.get("ordinal", page - 1)),
        "sheet_name": part.get("name"),
        "visibility": part.get("visibility", "visible"),
        "format": part.get("format"),
        "part_state": part.get("state"),
        "part_reason": part.get("reason"),
    }


def _collect_table_block(
    tbl: Table,
    tid: int,
    meta: Mapping[str, Any],
    page: int,
    covered_word_rows: set[int],
) -> DomainBlock | None:
    projected = list(tbl.project_table(tid, OCR_PROFILE_ORDER))
    if not projected:
        return None
    cells: list[dict[str, Any]] = []
    row_addresses: dict[int, dict[str, Any] | None] = {}
    row_numbers: dict[int, int] = {}
    max_r = 0
    max_c = 0
    first_addr: dict[str, Any] | None = None
    for (r_idx, c_idx), reading in sorted(projected, key=lambda pair: pair[0]):
        addr = dict(reading.address) if isinstance(reading.address, Mapping) else None
        if first_addr is None and addr is not None:
            first_addr = addr
        row_addresses.setdefault(r_idx, addr)
        row_numbers.setdefault(r_idx, r_idx + 1)
        max_r = max(max_r, r_idx + 1)
        max_c = max(max_c, c_idx + 1)
        for w_item in reading.words:
            w_row = (w_item.get("value") or {}).get("row")
            if isinstance(w_row, int):
                covered_word_rows.add(w_row)
        cell_entry: dict[str, Any] = {
            "row": r_idx,
            "physical_row": r_idx + 1,
            "col": c_idx,
            "text": reading.text,
            "profile": reading.profile,
            "conflict": bool(reading.conflict),
            "address": addr,
            "visibility": str(meta["visibility"]),
        }
        if reading.resolution is not None:
            cell_entry["resolution"] = dict(reading.resolution)
        if reading.secondary_readings is not None:
            cell_entry["secondary_readings"] = dict(reading.secondary_readings)
        cells.append(cell_entry)
    ncols = max(max_c, len(tbl.tables[tid].get("x", ())) - 1)
    pid = str(meta["part_id"] or f"p{page}")
    blk_meta = {**meta, "table_id": tid}
    if tbl.seals:
        blk_meta["seals"] = list(tbl.seals)
    return DomainBlock(
        block_id=f"{pid}-ocr-tbl{tid}",
        page=page,
        logical_page=page,
        role="table",
        text="",
        address=first_addr,
        visibility=str(meta["visibility"]),
        table={
            "rows": max_r,
            "cols": ncols,
            "cells": cells,
            "row_addresses": row_addresses,
            "row_numbers": row_numbers,
        },
        metadata=blk_meta,
    )


def _collect_stream_blocks(
    tbl: Table,
    meta: Mapping[str, Any],
    page: int,
    covered_word_rows: set[int],
) -> list[DomainBlock]:
    stream = tbl.stream_rows(OCR_PROFILE_ORDER)
    if stream is None:
        return []
    blocks: list[DomainBlock] = []
    pid = str(meta["part_id"] or f"p{page}")
    vis = str(meta["visibility"])
    if stream.above_text.strip():
        first_addr = (
            dict(stream.rows[0][1][min(stream.rows[0][1])].address)
            if stream.rows and stream.rows[0][1]
            else None
        )
        blocks.append(
            DomainBlock(
                block_id=f"{pid}-ocr-hdr",
                page=page,
                logical_page=page,
                role="title",
                text=stream.above_text.strip(),
                address=first_addr,
                visibility=vis,
                numbers=_extract_numbers(stream.above_text),
                metadata=dict(meta),
            )
        )
    cells: list[dict[str, Any]] = []
    row_addresses: dict[int, dict[str, Any] | None] = {}
    row_numbers: dict[int, int] = {}
    first_tbl_addr: dict[str, Any] | None = None
    for idx, (_ri, row_cells, _full) in enumerate(stream.rows):
        row_addr: dict[str, Any] | None = None
        for col, reading in sorted(row_cells.items()):
            addr = dict(reading.address) if isinstance(reading.address, Mapping) else None
            if row_addr is None and addr is not None:
                row_addr = addr
            if first_tbl_addr is None and addr is not None:
                first_tbl_addr = addr
            for w_item in reading.words:
                w_row = (w_item.get("value") or {}).get("row")
                if isinstance(w_row, int):
                    covered_word_rows.add(w_row)
            cells.append(
                {
                    "row": idx,
                    "physical_row": idx + 1,
                    "col": col,
                    "text": reading.text,
                    "profile": reading.profile,
                    "conflict": bool(reading.conflict),
                    "address": addr,
                    "visibility": vis,
                }
            )
        row_addresses[idx] = row_addr
        row_numbers[idx] = idx + 1
    if cells:
        blk_meta = {**meta}
        if tbl.seals:
            blk_meta["seals"] = list(tbl.seals)
        blocks.append(
            DomainBlock(
                block_id=f"{pid}-ocr-stream",
                page=page,
                logical_page=page,
                role="table",
                text="",
                address=first_tbl_addr,
                visibility=vis,
                table={
                    "rows": len(stream.rows),
                    "cols": stream.columns,
                    "cells": cells,
                    "row_addresses": row_addresses,
                    "row_numbers": row_numbers,
                },
                metadata=blk_meta,
            )
        )
    return blocks


def _collect_uncovered_text_blocks(
    tbl: Table,
    meta: Mapping[str, Any],
    page: int,
    covered_word_rows: set[int],
) -> list[DomainBlock]:
    pid = str(meta["part_id"] or f"p{page}")
    vis = str(meta["visibility"])
    blocks: list[DomainBlock] = []
    region_profiles = (tbl.items.get(1, {}).get("value") or {}).get("observation", {}).get("profiles") or {}
    chosen_profile = next((p for p in ("prepared", "ocr") if p in region_profiles), None)
    seen_line_words: set[int] = set()

    for row_no, item in sorted(tbl.items.items()):
        obs = (item.get("value") or {}).get("observation") or {}
        kind = obs.get("kind")
        addr = dict(item["address"]) if isinstance(item.get("address"), Mapping) else None
        if kind == "native":
            txt = str(obs.get("text") or "").strip()
            if txt:
                layer = str(obs.get("layer") or "visible")
                blocks.append(
                    DomainBlock(
                        block_id=f"{pid}-native-{row_no}",
                        page=page,
                        logical_page=page,
                        role="paragraph",
                        text=txt,
                        address=addr,
                        visibility="hidden" if layer == "hidden" else vis,
                        numbers=_extract_numbers(txt),
                        metadata={**meta, "obs_kind": "native", "layer": layer},
                    )
                )
        elif kind == "line" and (chosen_profile is None or obs.get("profile") == chosen_profile):
            word_ids = [int(wid) for wid in (obs.get("words") or ()) if isinstance(wid, int)]
            if not word_ids or all(wid in covered_word_rows for wid in word_ids):
                continue
            parts: list[str] = []
            for wid in word_ids:
                if wid in covered_word_rows:
                    continue
                seen_line_words.add(wid)
                w_obs = (tbl.items.get(wid, {}).get("value") or {}).get("observation") or {}
                w_txt = str(w_obs.get("text") or "").strip()
                if w_txt:
                    parts.append(w_txt)
            line_text = " ".join(parts).strip()
            if line_text:
                blocks.append(
                    DomainBlock(
                        block_id=f"{pid}-line-{row_no}",
                        page=page,
                        logical_page=page,
                        role="paragraph",
                        text=line_text,
                        address=addr,
                        visibility=vis,
                        numbers=_extract_numbers(line_text),
                        metadata={**meta, "obs_kind": "line", "profile": obs.get("profile")},
                    )
                )
    return blocks


def _degrade_partial_ocr_blocks(
    part_items: Sequence[Mapping[str, Any]],
    meta: Mapping[str, Any],
    page: int,
    error_reason: str,
) -> list[DomainBlock]:
    pid = str(meta["part_id"] or f"p{page}")
    vis = str(meta["visibility"])
    blocks: list[DomainBlock] = []
    for idx, item in enumerate(part_items, 1):
        obs = (item.get("value") or {}).get("observation")
        if not isinstance(obs, Mapping):
            continue
        kind = obs.get("kind")
        if kind not in ("native", "word"):
            continue
        txt = str(obs.get("text") or "").strip()
        if not txt:
            continue
        addr = dict(item["address"]) if isinstance(item.get("address"), Mapping) else None
        blocks.append(
            DomainBlock(
                block_id=f"{pid}-partial-{idx}",
                page=page,
                logical_page=page,
                role="paragraph",
                text=txt,
                address=addr,
                visibility=vis,
                numbers=_extract_numbers(txt),
                metadata={**meta, "obs_kind": str(kind), "ocr_degraded": error_reason},
            )
        )
    return blocks


def build_ocr_part_blocks(
    part: Mapping[str, Any],
    part_items: Sequence[Mapping[str, Any]],
    page: int,
) -> list[DomainBlock]:
    """Convert OCR observation items into structured table and uncovered text DomainBlocks."""
    meta = _part_meta(part, page)
    try:
        tbl = Table(part_items)
    except ValueError as exc:
        return _degrade_partial_ocr_blocks(part_items, meta, page, str(exc))

    blocks: list[DomainBlock] = []
    covered_word_rows: set[int] = set()
    if tbl.tables:
        for tid in tbl.tables:
            blk = _collect_table_block(tbl, tid, meta, page, covered_word_rows)
            if blk is not None:
                blocks.append(blk)
    else:
        blocks.extend(_collect_stream_blocks(tbl, meta, page, covered_word_rows))
    blocks.extend(_collect_uncovered_text_blocks(tbl, meta, page, covered_word_rows))
    return blocks


__all__ = ["OCR_PROFILE_ORDER", "build_ocr_part_blocks", "is_ocr_observation_items"]
