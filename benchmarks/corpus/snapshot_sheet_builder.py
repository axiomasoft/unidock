"""Spreadsheet worksheet block builder converting reader-worker records into zoned reference-snapshot/1 tables."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from adapters.common.numeric import format_decimal_plain, parse_decimal_strict
from adapters.common.sheet_zones import (
    DEFAULT_SHEET_ZONE_POLICY,
    SheetCellRecord,
    extract_declared_hidden_cols,
    partition_sheet_cells,
)

_SHEET_A4_W_MPT = 842000
_SHEET_A4_H_MPT = 595000
_CELL_REF_RE = re.compile(r"^([A-Z]+)([0-9]+)$")
_RANGE_RE = re.compile(r"^([A-Z]+[0-9]+):([A-Z]+[0-9]+)$")
_FLOAT_ARTIFACT_RE = re.compile(r"(?:0{5,}|9{5,})\d?$")
# Match the length accepted by the shared strict parser. Never expand an
# arbitrary exponent from a document into an unbounded plain string.
_MAX_NUMERIC_CHARS = 80


def _sheet_number(lexeme: str) -> Decimal | None:
    s = lexeme.strip()
    if "e" not in s.lower():
        return parse_decimal_strict(lexeme, reject_ambiguous_three_digit=False)
    if len(s) > _MAX_NUMERIC_CHARS or "_" in s:
        return None
    try:
        value = Decimal(s)
    except InvalidOperation:
        return None
    return value if value.is_finite() else None


def normalize_float_lexeme(lexeme: str) -> str:
    return _display_number(lexeme, _sheet_number(lexeme))


def _display_number(lexeme: str, value: Decimal | None) -> str:
    """Keep the spreadsheet display convention separate from the exact cache value."""
    s = lexeme.strip()
    mantissa, exponent, _ = s.lower().partition("e")
    display_artifact = "." in mantissa and _FLOAT_ARTIFACT_RE.search(mantissa)
    if not (exponent or display_artifact):
        return lexeme
    if value is None or abs(value.adjusted()) >= _MAX_NUMERIC_CHARS:
        return lexeme
    display = value
    if display_artifact:
        rounded = Decimal(format(value, ".12g"))
        if abs(rounded - value) <= max(Decimal(1), abs(value)) * Decimal("1e-12"):
            display = rounded
    out = format_decimal_plain(display, strip_trailing_zeros=True)
    if len(out) > _MAX_NUMERIC_CHARS or (not exponent and len(out) >= len(s)):
        return lexeme
    return out


def col_to_idx(letters: str) -> int:
    val = 0
    for ch in letters:
        val = val * 26 + (ord(ch) - ord("A") + 1)
    return val - 1


def parse_cell_ref(ref: str) -> tuple[int, int] | None:
    m = _CELL_REF_RE.fullmatch(ref.strip().upper())
    if not m:
        return None
    col_s, row_s = m.groups()
    return int(row_s) - 1, col_to_idx(col_s)


def parse_merges(merge_spans: list[Any]) -> dict[tuple[int, int], tuple[int, int]]:
    spans: dict[tuple[int, int], tuple[int, int]] = {}
    for item in merge_spans:
        if isinstance(item, (list, tuple)) and len(item) == 4:
            try:
                top, bottom, left, right = (int(v) for v in item)
            except (TypeError, ValueError):
                continue
            if top >= 0 and left >= 0 and bottom >= top and right >= left:
                spans[(top, left)] = (bottom - top + 1, right - left + 1)
            continue
        m = _RANGE_RE.fullmatch(str(item).strip().upper())
        if not m:
            continue
        start = parse_cell_ref(m.group(1))
        end = parse_cell_ref(m.group(2))
        if start and end and end[0] >= start[0] and end[1] >= start[1]:
            spans[start] = (end[0] - start[0] + 1, end[1] - start[1] + 1)
    return spans


def _build_cell_record(
    part_id: str,
    ref: str,
    cell: Mapping[str, Any],
    rec_strings: Mapping[str, Any],
    merge_spans: Mapping[tuple[int, int], tuple[int, int]],
    rc: tuple[int, int],
    rec_hidden: bool,
) -> SheetCellRecord | None:
    r, c = rc
    cache = cell.get("cache")
    if not isinstance(cache, Mapping):
        cache = {}
    raw_state = str(cache.get("state") or "absent")
    cell_type = str(cell.get("type") or "")
    raw_lexeme = "" if cache.get("lexeme") is None else str(cache.get("lexeme"))
    cell_ref = str(cell.get("cell") or ref)
    resolved = rec_strings.get(ref)
    if resolved is None:
        resolved = rec_strings.get(cell_ref)
    lexeme = raw_lexeme if resolved is None else str(resolved)
    formula = cell.get("formula") if isinstance(cell.get("formula"), Mapping) else None
    is_merge_origin = rc in merge_spans
    val_dec: Decimal | None = None
    is_error = False
    if raw_state in ("error", "gap") or cell_type == "e":
        vstate, text, is_critical, is_error = "gap", lexeme, False, True
    elif raw_state == "absent" and formula is not None:
        vstate, text, is_critical, is_error = (
            "gap",
            (f"={formula['source']}" if formula.get("source") else ""),
            False,
            True,
        )
    elif raw_state in ("empty", "empty_string") or not lexeme.strip():
        if not is_merge_origin and formula is None:
            return None
        vstate, text, is_critical = "empty", "", False
    else:
        if cell_type == "n" and resolved is None:
            val_dec = _sheet_number(lexeme)
            text = _display_number(lexeme, val_dec)
        else:
            val_dec = parse_decimal_strict(lexeme, reject_ambiguous_three_digit=False)
            text = lexeme
        vstate = "zero" if (val_dec is not None and val_dec == 0) else "present"
        is_critical = (cell_type in ("n", "d") or val_dec is not None) and bool(lexeme.strip())
    entry: dict[str, Any] = {"row": r, "col": c, "text": text, "value_state": vstate, "address_ref": f"{part_id}!{ref}"}
    if is_merge_origin:
        rs, cs = merge_spans[rc]
        if rs > 1:
            entry["rowspan"] = rs
        if cs > 1:
            entry["colspan"] = cs
    if is_critical:
        entry["critical"] = True
    vis_obj = cell.get("visibility")
    if not isinstance(vis_obj, Mapping):
        vis_obj = {}
    return SheetCellRecord(
        row=r,
        col=c,
        entry=entry,
        row_hidden=bool(vis_obj.get("row")) or rec_hidden,
        col_hidden=bool(vis_obj.get("col")),
        is_numeric=val_dec is not None,
        is_nonzero_numeric=(val_dec is not None and val_dec != 0),
        is_zero=(val_dec is not None and val_dec == 0),
        is_error=is_error,
        decimal_value=val_dec,
    )


def _build_aux_table_block(part_id: str, suffix: str, label: str, aux_cells: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "block_id": f"{part_id}:{suffix}",
        "role": "table",
        "bbox": [0, 0, _SHEET_A4_W_MPT, _SHEET_A4_H_MPT],
        "text": label,
        "visibility": "hidden",
        "criticality": "normal",
        "address_ref": f"{part_id}:{suffix}",
        "table": {
            "rows": max(c["row"] for c in aux_cells) + 1,
            "cols": max(c["col"] for c in aux_cells) + 1,
            "cells": aux_cells,
        },
    }


def _collect_records(
    part_id: str,
    records: list[dict[str, Any]],
    merge_spans: Mapping[tuple[int, int], tuple[int, int]],
) -> tuple[list[SheetCellRecord], list[dict[str, Any]]]:
    cell_records: list[SheetCellRecord] = []
    seen_coords: set[tuple[int, int]] = set()
    xml_blocks: list[dict[str, Any]] = []
    for rec in records:
        rec_cells = rec.get("cells")
        if not isinstance(rec_cells, dict) or not rec_cells:
            if "path" in rec and ("text" in rec or "attributes" in rec):
                xml_blocks.append(rec)
            continue
        rec_hidden = bool(rec.get("hidden"))
        rec_strings = rec.get("strings")
        if not isinstance(rec_strings, dict):
            rec_strings = {}
        for ref, cell in rec_cells.items():
            if not isinstance(cell, dict):
                continue
            rc = parse_cell_ref(str(cell.get("cell") or ref))
            if rc is None or rc in seen_coords:
                continue
            item = _build_cell_record(part_id, ref, cell, rec_strings, merge_spans, rc, rec_hidden)
            if item is not None:
                cell_records.append(item)
                seen_coords.add(rc)
    return cell_records, xml_blocks


def build_sheet_blocks_zoned(
    part_id: str,
    records: list[dict[str, Any]],
    locator: Mapping[str, Any],
    *,
    fallback_structured: Callable[[str, list[dict[str, Any]]], list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Build primary visible table block plus optional hidden_nonzero / outside_print_area blocks."""
    merge_spans: dict[tuple[int, int], tuple[int, int]] = {}
    if isinstance(locator.get("merge_spans"), list):
        merge_spans.update(parse_merges(locator["merge_spans"]))
    for rec in records:
        if isinstance(rec.get("merge_spans"), list):
            merge_spans.update(parse_merges(rec["merge_spans"]))
    cell_records, xml_blocks = _collect_records(part_id, records, merge_spans)
    if not cell_records:
        return fallback_structured(part_id, xml_blocks) if xml_blocks else []
    sheet_name = str(locator.get("name") or part_id)
    sheet_hidden = str(locator.get("visibility") or "visible").lower() in ("hidden", "veryhidden")
    if sheet_hidden:
        cells = sorted((rec.entry for rec in cell_records), key=lambda item: (item["row"], item["col"]))
        return [
            {
                "block_id": f"{part_id}:table",
                "role": "table",
                "bbox": [0, 0, _SHEET_A4_W_MPT, _SHEET_A4_H_MPT],
                "text": sheet_name,
                "visibility": "hidden",
                "criticality": "critical",
                "address_ref": part_id,
                "table": {
                    "rows": max(c["row"] for c in cells) + 1,
                    "cols": max(c["col"] for c in cells) + 1,
                    "cells": cells,
                },
            }
        ]
    part = partition_sheet_cells(
        cell_records,
        print_area=locator.get("print_area"),
        declared_hidden_cols=extract_declared_hidden_cols(records),
        policy=DEFAULT_SHEET_ZONE_POLICY,
    )
    v_rows = (max(c["row"] for c in part.visible_cells) + 1) if part.visible_cells else 0
    v_cols = (max(c["col"] for c in part.visible_cells) + 1) if part.visible_cells else 0
    tbl: dict[str, Any] = {"rows": v_rows, "cols": v_cols, "cells": part.visible_cells}
    if part.hidden_bands:
        tbl["hidden_bands"] = part.hidden_bands
    if part.hidden_cols:
        tbl["hidden_cols"] = part.hidden_cols
    if part.hidden_col_cell_count:
        tbl["hidden_col_cell_count"] = part.hidden_col_cell_count
    if part.print_area:
        tbl["print_area"] = part.print_area
    if part.source_rows > v_rows:
        tbl["source_rows"] = part.source_rows
    if part.source_cols > v_cols:
        tbl["source_cols"] = part.source_cols
    blocks: list[dict[str, Any]] = [
        {
            "block_id": f"{part_id}:table",
            "role": "table",
            "bbox": [0, 0, _SHEET_A4_W_MPT, _SHEET_A4_H_MPT],
            "text": sheet_name,
            "visibility": "visible",
            "criticality": "critical",
            "address_ref": part_id,
            "table": tbl,
        }
    ]
    if part.hidden_nonzero_cells:
        blocks.append(
            _build_aux_table_block(
                part_id, "hidden_nonzero", f"{sheet_name} (скрытые строки с числами)", part.hidden_nonzero_cells
            )
        )
    if part.outside_print_cells:
        blocks.append(
            _build_aux_table_block(
                part_id, "outside_print_area", f"{sheet_name} (вне области печати)", part.outside_print_cells
            )
        )
    return blocks
