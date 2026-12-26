"""Block builders converting reader-worker records into reference-snapshot/1 pages."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
import json
import re
from typing import Any

_SHEET_A4_W_MPT = 842000
_SHEET_A4_H_MPT = 595000
_DOC_A4_W_MPT = 595000
_DOC_A4_H_MPT = 842000
_CELL_REF_RE = re.compile(r"^([A-Z]+)([0-9]+)$")
_RANGE_RE = re.compile(r"^([A-Z]+[0-9]+):([A-Z]+[0-9]+)$")
_NUM_RE = re.compile(r"^[+−-]?[0-9]+(?:[\s\u00a0][0-9]{3})*(?:[.,][0-9]+)?$")
_DOCX_TBL_RE = re.compile(r"^(.*/tbl\[(\d+)\])/tr\[(\d+)\]/tc\[(\d+)\](?:/.*)?$")
_DOCX_PARA_RE = re.compile(r"^(.*/p\[\d+\])(?:/.*)?$")
_FLOAT_ARTIFACT_RE = re.compile(r"(?:0{5,}|9{5,})\d?$|[eE][+-]?\d+$")
_MAX_STD_BLOCKS_PER_PART = 25000


def _normalize_float_lexeme(lexeme: str) -> str:
    """Normalize raw IEEE-754 float artifacts while preserving exact Decimal values."""
    s = lexeme.strip()
    if not s or not _FLOAT_ARTIFACT_RE.search(s):
        return lexeme
    try:
        fv = float(s)
    except ValueError:
        return lexeme
    import math

    if not math.isfinite(fv):
        return lexeme
    cand_s = f"{fv:.12g}"
    try:
        dec = Decimal(cand_s)
    except InvalidOperation:
        return lexeme
    if not dec.is_finite():
        return lexeme
    # Accept when exact or within 1-ULP IEEE-754 drift (for long 00000/99999 artifacts or scientific notation).
    rel_err = abs(float(dec) - fv) / max(1.0, abs(fv))
    if rel_err > 1e-12:
        return lexeme
    out = format(dec, "f")
    if "e" not in s.lower() and len(out) >= len(s):
        return lexeme
    return out


def _parse_merges(merge_spans: list[Any]) -> dict[tuple[int, int], tuple[int, int]]:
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
        start = _parse_cell_ref(m.group(1))
        end = _parse_cell_ref(m.group(2))
        if start and end and end[0] >= start[0] and end[1] >= start[1]:
            spans[start] = (end[0] - start[0] + 1, end[1] - start[1] + 1)
    return spans


def build_sheet_blocks(
    part_id: str,
    records: list[dict[str, Any]],
    locator: Mapping[str, Any],
) -> list[dict[str, Any]]:
    cells: list[dict[str, Any]] = []
    max_r = -1
    max_c = -1
    merge_spans: dict[tuple[int, int], tuple[int, int]] = {}
    seen_coords: set[tuple[int, int]] = set()
    sheet_hidden = str(locator.get("visibility") or "visible").lower() in ("hidden", "veryhidden")
    xml_blocks: list[dict[str, Any]] = []

    # Pass 1: collect all merges from part locator (incl. BIFF8 4-int spans) and every record.
    if isinstance(locator.get("merge_spans"), list):
        merge_spans.update(_parse_merges(locator["merge_spans"]))
    for rec in records:
        if isinstance(rec.get("merge_spans"), list):
            merge_spans.update(_parse_merges(rec["merge_spans"]))

    # Pass 2: build cells with resolved sharedStrings, canonical decimals, and exact value_state.
    for rec in records:
        rec_cells = rec.get("cells")
        if not isinstance(rec_cells, dict) or not rec_cells:
            if "path" in rec and ("text" in rec or "attributes" in rec):
                xml_blocks.append(rec)
            continue
        rec_strings = rec.get("strings") if isinstance(rec.get("strings"), dict) else {}
        for ref, cell in rec_cells.items():
            if not isinstance(cell, dict):
                continue
            cell_ref = str(cell.get("cell") or ref)
            rc = _parse_cell_ref(cell_ref)
            if rc is None or rc in seen_coords:
                continue
            r, c = rc
            cache = cell.get("cache") if isinstance(cell.get("cache"), dict) else {}
            raw_state = str(cache.get("state") or "absent")
            cell_type = str(cell.get("type") or "")
            raw_lexeme = "" if cache.get("lexeme") is None else str(cache.get("lexeme"))
            if ref in rec_strings and rec_strings[ref] is not None:
                lexeme = str(rec_strings[ref])
            elif cell_ref in rec_strings and rec_strings[cell_ref] is not None:
                lexeme = str(rec_strings[cell_ref])
            elif cell_type == "n" and raw_lexeme:
                lexeme = _normalize_float_lexeme(raw_lexeme)
            else:
                lexeme = raw_lexeme
            formula = cell.get("formula") if isinstance(cell.get("formula"), dict) else None
            is_merge_origin = rc in merge_spans

            if raw_state in ("error", "gap") or cell_type == "e":
                vstate = "gap"
                text = lexeme
                is_critical = False
            elif raw_state == "absent" and formula is not None:
                vstate = "gap"
                text = f"={formula['source']}" if formula.get("source") else ""
                is_critical = False
            elif raw_state in ("empty", "empty_string") or not lexeme.strip():
                if not is_merge_origin and formula is None:
                    continue
                vstate = "empty"
                text = ""
                is_critical = False
            else:
                val_dec = _parse_decimal(lexeme)
                vstate = "zero" if (val_dec is not None and val_dec == 0) else "present"
                text = lexeme
                is_critical = (cell_type in ("n", "d") or val_dec is not None) and bool(lexeme.strip())

            entry: dict[str, Any] = {
                "row": r,
                "col": c,
                "text": text,
                "value_state": vstate,
                "address_ref": f"{part_id}!{ref}",
            }
            if is_merge_origin:
                rs, cs = merge_spans[rc]
                if rs > 1:
                    entry["rowspan"] = rs
                if cs > 1:
                    entry["colspan"] = cs
            if is_critical:
                entry["critical"] = True
            seen_coords.add(rc)
            cells.append(entry)
            if r > max_r:
                max_r = r
            if c > max_c:
                max_c = c

    blocks: list[dict[str, Any]] = []
    if cells:
        cells.sort(key=lambda item: (item["row"], item["col"]))
        vis = "hidden" if sheet_hidden else "visible"
        blocks.append(
            {
                "block_id": f"{part_id}:table",
                "role": "table",
                "bbox": [0, 0, _SHEET_A4_W_MPT, _SHEET_A4_H_MPT],
                "text": str(locator.get("name") or part_id),
                "visibility": vis,
                "criticality": "critical",
                "address_ref": part_id,
                "table": {"rows": max_r + 1, "cols": max_c + 1, "cells": cells},
            }
        )
    elif xml_blocks:
        blocks.extend(build_structured_blocks(part_id, xml_blocks))
    return blocks


def _col_to_idx(letters: str) -> int:
    val = 0
    for ch in letters:
        val = val * 26 + (ord(ch) - ord("A") + 1)
    return val - 1


def _parse_cell_ref(ref: str) -> tuple[int, int] | None:
    m = _CELL_REF_RE.fullmatch(ref.strip().upper())
    if not m:
        return None
    col_s, row_s = m.groups()
    return int(row_s) - 1, _col_to_idx(col_s)


def _parse_decimal(text: str) -> Decimal | None:
    s = " ".join(text.split())
    if not _NUM_RE.fullmatch(s):
        return None
    clean = s.replace(" ", "").replace("\u00a0", "").replace("−", "-").replace(",", ".")
    try:
        return Decimal(clean)
    except InvalidOperation:
        return None


def unpack_block_records(
    block_data: Mapping[str, Any],
    seg_buf: dict[str, dict[int, str]],
) -> list[dict[str, Any]]:
    """Expand grouped rows and reassemble fragmented >1 MiB rows."""
    if "fragment" in block_data and "record" in block_data:
        rec_id = str(block_data["record"])
        seg_idx = int(block_data["segment"])
        seg_buf[rec_id][seg_idx] = str(block_data["fragment"])
        if block_data.get("last"):
            parts = seg_buf.pop(rec_id)
            raw = "".join(parts[i] for i in sorted(parts))
            return [json.loads(raw)]
        return []
    if block_data.get("kind") == "rows" and isinstance(block_data.get("records"), list):
        return [r for r in block_data["records"] if isinstance(r, dict)]
    return [dict(block_data)]


def build_docx_blocks(part_id: str, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    para_chunks: dict[str, list[str]] = defaultdict(list)
    tables: dict[str, dict[tuple[int, int], list[str]]] = defaultdict(lambda: defaultdict(list))
    seen_elements: list[tuple[str, str]] = []

    for rec in records:
        path = str(rec.get("path") or "")
        tag = str(rec.get("tag") or "")
        text = str(rec.get("text") or "")
        if not path:
            continue
        tm = _DOCX_TBL_RE.match(path)
        if tm:
            t_key, _t_idx, tr_s, tc_s = tm.groups()
            if t_key not in tables:
                seen_elements.append(("table", t_key))
            if tag == "t" and text:
                tables[t_key][(int(tr_s) - 1, int(tc_s) - 1)].append(text)
            elif tag == "tab":
                tables[t_key][(int(tr_s) - 1, int(tc_s) - 1)].append("\t")
            elif tag == "br":
                tables[t_key][(int(tr_s) - 1, int(tc_s) - 1)].append("\n")
            continue
        pm = _DOCX_PARA_RE.match(path)
        if pm:
            p_key = pm.group(1)
            if p_key not in para_chunks:
                seen_elements.append(("para", p_key))
            if tag == "t" and text:
                para_chunks[p_key].append(text)
            elif tag == "tab":
                para_chunks[p_key].append("\t")
            elif tag == "br":
                para_chunks[p_key].append("\n")
        elif text.strip():
            key = f"other:{len(seen_elements)}"
            para_chunks[key].append(text)
            seen_elements.append(("para", key))

    blocks: list[dict[str, Any]] = []
    y = 20000
    for kind, key in seen_elements:
        if kind == "para":
            joined = "".join(para_chunks[key]).strip()
            if not joined:
                continue
            role = "title" if not blocks and len(joined) <= 160 else "paragraph"
            blocks.append(
                {
                    "block_id": f"{part_id}:p{len(blocks) + 1}",
                    "role": role,
                    "bbox": [20000, y, _DOC_A4_W_MPT - 20000, y + 14000],
                    "text": joined,
                    "visibility": "visible",
                    "criticality": "normal",
                    "address_ref": f"{part_id}:{key}",
                }
            )
            y = min(y + 18000, _DOC_A4_H_MPT - 100000)
        else:
            cmap = tables[key]
            if not cmap:
                continue
            max_r = max(rc[0] for rc in cmap)
            max_c = max(rc[1] for rc in cmap)
            cells: list[dict[str, Any]] = []
            for (r, c), chunks in sorted(cmap.items()):
                cell_text = "".join(chunks).strip()
                if not cell_text:
                    continue
                val_dec = _parse_decimal(cell_text)
                entry: dict[str, Any] = {
                    "row": r,
                    "col": c,
                    "text": cell_text,
                    "value_state": "zero" if (val_dec is not None and val_dec == 0) else "present",
                    "address_ref": f"{part_id}:{key}:r{r + 1}c{c + 1}",
                }
                if val_dec is not None:
                    entry["critical"] = True
                cells.append(entry)
            if cells:
                y1 = max(y + 10000, min(y + 80000, _DOC_A4_H_MPT - 20000))
                blocks.append(
                    {
                        "block_id": f"{part_id}:tbl{len(blocks) + 1}",
                        "role": "table",
                        "bbox": [20000, y, _DOC_A4_W_MPT - 20000, y1],
                        "text": f"table {max_r + 1}x{max_c + 1}",
                        "visibility": "visible",
                        "criticality": "critical",
                        "address_ref": f"{part_id}:{key}",
                        "table": {"rows": max_r + 1, "cols": max_c + 1, "cells": cells},
                    }
                )
                y = min(y + 90000, _DOC_A4_H_MPT - 100000)
    return blocks


def build_structured_blocks(part_id: str, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    y = 20000
    for idx, rec in enumerate(records[:_MAX_STD_BLOCKS_PER_PART], 1):
        text = str(rec.get("text") or "").strip("\r\n")
        attrs = rec.get("attributes") if isinstance(rec.get("attributes"), dict) else {}
        path = str(rec.get("path") or "")
        if attrs and not text:
            text = " ".join(f"{k}={v}" for k, v in sorted(attrs.items()))
        elif attrs and text:
            attr_s = " ".join(f"{k}={v}" for k, v in sorted(attrs.items()))
            text = f"{text} [{attr_s}]"
        if not text.strip():
            continue
        addr = f"{part_id}:{path}" if path else f"{part_id}:row{rec.get('row', idx)}"
        blocks.append(
            {
                "block_id": f"{part_id}:b{idx}",
                "role": "paragraph",
                "bbox": [20000, y, _DOC_A4_W_MPT - 20000, y + 10000],
                "text": text,
                "visibility": "visible",
                "criticality": "critical" if _parse_decimal(text) is not None else "normal",
                "address_ref": addr,
            }
        )
        y = min(y + 12000, _DOC_A4_H_MPT - 30000)
    return blocks


def gap_block(part_id: str, reason: str, idx: int) -> dict[str, Any]:
    return {
        "block_id": f"{part_id}:gap{idx}",
        "role": "unreadable",
        "bbox": [0, 0, 100000, 20000],
        "text": f"gap:{reason}",
        "visibility": "visible",
        "criticality": "normal",
        "value_state": "gap",
        "address_ref": part_id,
    }


def native_result_to_pages(
    fmt: str,
    result: Mapping[str, Any],
    *,
    prefix: str = "",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    parts = result["parts"]
    blocks_by_part: dict[str, list[dict[str, Any]]] = defaultdict(list)
    seg_buf: dict[str, dict[int, str]] = defaultdict(dict)
    for item in result["blocks"]:
        pid = item["part"]
        blocks_by_part[pid].extend(unpack_block_records(item["data"], seg_buf))
    gaps_by_part: dict[str, list[str]] = defaultdict(list)
    for g in result["gaps"]:
        gaps_by_part[str(g["part"])].append(str(g["reason"]))

    discrepancies: list[dict[str, Any]] = []
    pages: list[dict[str, Any]] = []
    is_sheet_fmt = fmt in ("xlsx", "xlsm", "xlsb", "ods", "xls", "doc")

    for pno, pmsg in enumerate(parts, 1):
        pid = str(pmsg["part"])
        full_pid = f"{prefix}{pid}"
        locator = pmsg.get("locator") or {}
        recs = blocks_by_part.get(pid, [])
        if is_sheet_fmt and (pid.startswith("sheet") or locator.get("kind") == "worksheet"):
            page_blocks = build_sheet_blocks(full_pid, recs, locator)
            w_mpt, h_mpt = _SHEET_A4_W_MPT, _SHEET_A4_H_MPT
        elif fmt == "docx":
            page_blocks = build_docx_blocks(full_pid, recs)
            w_mpt, h_mpt = _DOC_A4_W_MPT, _DOC_A4_H_MPT
        else:
            page_blocks = build_structured_blocks(full_pid, recs)
            w_mpt, h_mpt = _DOC_A4_W_MPT, _DOC_A4_H_MPT

        for g_idx, reason in enumerate(gaps_by_part.get(pid, []), 1):
            page_blocks.append(gap_block(full_pid, reason, g_idx))
            discrepancies.append({"type": "reader_gap", "part": full_pid, "reason": reason})

        pages.append(
            {
                "page": pno,
                "width_mpt": w_mpt,
                "height_mpt": h_mpt,
                "rotation": 0,
                "blocks": page_blocks,
            }
        )

    if not pages:
        reason = str((result.get("probe") or {}).get("result") or "empty_document")
        discrepancies.append({"type": "probe_not_supported", "reason": reason})
        pages.append(
            {
                "page": 1,
                "width_mpt": _DOC_A4_W_MPT,
                "height_mpt": _DOC_A4_H_MPT,
                "rotation": 0,
                "blocks": [gap_block(f"{prefix}root", reason, 1)],
            }
        )
    return pages, discrepancies
