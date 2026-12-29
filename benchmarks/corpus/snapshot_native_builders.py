"""Block builders converting reader-worker records into reference-snapshot/1 pages."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
import json
import re
from typing import Any

from adapters.common.numeric import parse_decimal_strict
from benchmarks.corpus.snapshot_completeness import (
    append_stream_gap_blocks,
    audit_native_completeness,
    collect_dangling_fragment_issues,
    validate_stream_end,
)
from benchmarks.corpus.snapshot_docx_builder import build_docx_blocks as build_docx_blocks
from benchmarks.corpus.snapshot_rtf_builder import build_rtf_blocks


@dataclass(frozen=True)
class NativeGapPolicy:
    """Distinguish informational BIFF projection notices from true content-loss gaps."""

    informational_biff_reasons: frozenset[str] = frozenset({"biff_formula_projection", "biff_display"})


_DEFAULT_GAP_POLICY = NativeGapPolicy()

_SHEET_A4_W_MPT = 842000
_SHEET_A4_H_MPT = 595000
_DOC_A4_W_MPT = 595000
_DOC_A4_H_MPT = 842000
_CELL_REF_RE = re.compile(r"^([A-Z]+)([0-9]+)$")
_RANGE_RE = re.compile(r"^([A-Z]+[0-9]+):([A-Z]+[0-9]+)$")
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
    return parse_decimal_strict(text, reject_ambiguous_three_digit=False)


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


def _format_supplementary_record(rec: Mapping[str, Any]) -> str:
    kind = str(rec.get("kind") or "")
    if kind == "external_link_target":
        target = str(rec.get("target") or "")
        mode = str(rec.get("target_mode") or "")
        return f"external_link:{target}" + (f" ({mode})" if mode else "")
    if kind == "external_link_cache":
        sheet = str(rec.get("sheet_name") or f"sheet{rec.get('sheet_id') or ''}")
        cell = str(rec.get("cell") or "")
        lex = str(rec.get("lexeme") or "")
        return f"{sheet}!{cell}={lex}" if (cell or lex) else ""
    if kind == "threaded_comment":
        ref = str(rec.get("ref") or "")
        body = str(rec.get("text") or "")
        return f"comment:{ref}: {body}".strip() if body else ""
    if kind == "pivot_source":
        return f"pivot_source:{rec.get('sheet') or ''}!{rec.get('ref') or rec.get('name') or ''}"
    if kind == "pivot_field":
        return f"pivot_field:{rec.get('name') or ''}"
    if kind == "pivot_records_summary":
        return f"pivot_records={rec.get('record_count') or 0}"
    if kind in ("chart_label", "chart_formula"):
        body = str(rec.get("text") or "")
        return f"{kind}:{body}" if body else ""
    return ""


def _build_external_link_tables(
    part_id: str,
    cache_records: list[dict[str, Any]],
    start_y: int,
) -> tuple[list[dict[str, Any]], int]:
    """Group external_link_cache records into one table block per external sheet."""
    by_sheet: dict[str, dict[tuple[int, int], dict[str, Any]]] = {}
    for rec in cache_records:
        sheet = str(rec.get("sheet_name") or f"sheet{rec.get('sheet_id') or ''}")
        cell_ref = str(rec.get("cell") or "")
        rc = _parse_cell_ref(cell_ref)
        if rc is None:
            continue
        lex = "" if rec.get("lexeme") is None else str(rec.get("lexeme"))
        val_dec = _parse_decimal(lex) if lex.strip() else None
        if not lex.strip():
            vstate = "empty"
        elif lex.startswith("#"):
            vstate = "gap"
        elif val_dec is not None and val_dec == 0:
            vstate = "zero"
        else:
            vstate = "present"
        entry: dict[str, Any] = {
            "row": rc[0],
            "col": rc[1],
            "text": lex,
            "value_state": vstate,
            "address_ref": f"{part_id}:{sheet}!{cell_ref}",
        }
        if val_dec is not None and vstate != "gap":
            entry["critical"] = True
        by_sheet.setdefault(sheet, {})[rc] = entry

    blocks: list[dict[str, Any]] = []
    y = start_y
    for t_idx, (sheet, cell_map) in enumerate(by_sheet.items(), 1):
        if not cell_map:
            continue
        cells = [cell_map[rc] for rc in sorted(cell_map)]
        max_r = max(rc[0] for rc in cell_map)
        max_c = max(rc[1] for rc in cell_map)
        y1 = max(y + 10000, min(y + 80000, _DOC_A4_H_MPT - 20000))
        blocks.append(
            {
                "block_id": f"{part_id}:ext{t_idx}",
                "role": "table",
                "bbox": [20000, y, _DOC_A4_W_MPT - 20000, y1],
                "text": sheet,
                "visibility": "visible",
                "criticality": "normal",
                "address_ref": f"{part_id}:{sheet}",
                "table": {"rows": max_r + 1, "cols": max_c + 1, "cells": cells},
            }
        )
        y = min(y + 90000, _DOC_A4_H_MPT - 100000)
    return blocks, y


def build_structured_blocks(
    part_id: str,
    records: list[dict[str, Any]],
    *,
    limit: int = _MAX_STD_BLOCKS_PER_PART,
    discrepancies: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    ext_cache_records: list[dict[str, Any]] = []
    y = 20000
    for idx, rec in enumerate(records[:limit], 1):
        if rec.get("kind") == "external_link_cache":
            ext_cache_records.append(rec)
            continue
        text = str(rec.get("text") or "").strip("\r\n")
        attrs = rec.get("attributes") if isinstance(rec.get("attributes"), dict) else {}
        path = str(rec.get("path") or "")
        if not text and rec.get("kind"):
            text = _format_supplementary_record(rec)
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
    if ext_cache_records:
        ext_blocks, _ = _build_external_link_tables(part_id, ext_cache_records, y)
        blocks.extend(ext_blocks)
    if len(records) > limit:
        blocks.append(gap_block(part_id, "block_limit_truncated", 1))
        if discrepancies is not None:
            discrepancies.append(
                {
                    "type": "part_truncated",
                    "part": part_id,
                    "total_records": len(records),
                    "limit": limit,
                }
            )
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


def _sheet_has_gap_cell(page_blocks: list[dict[str, Any]]) -> bool:
    for blk in page_blocks:
        tbl = blk.get("table")
        if isinstance(tbl, Mapping):
            for cell in tbl.get("cells") or ():
                if cell.get("value_state") == "gap":
                    return True
    return False


def native_result_to_pages(
    fmt: str,
    result: Mapping[str, Any],
    *,
    prefix: str = "",
    gap_policy: NativeGapPolicy = _DEFAULT_GAP_POLICY,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    parts = result["parts"]
    blocks_by_part: dict[str, list[dict[str, Any]]] = defaultdict(list)
    seg_buf: dict[str, dict[int, str]] = defaultdict(dict)
    part_for_rec: dict[str, str] = {}
    for item in result["blocks"]:
        pid = item["part"]
        data = item["data"]
        if isinstance(data, Mapping) and "fragment" in data and "record" in data:
            part_for_rec[str(data["record"])] = str(pid)
        blocks_by_part[pid].extend(unpack_block_records(data, seg_buf))
    gaps_by_part: dict[str, list[str]] = defaultdict(list)
    for g in result["gaps"]:
        gaps_by_part[str(g["part"])].append(str(g["reason"]))

    discrepancies: list[dict[str, Any]] = []
    stream_issue = validate_stream_end(result, parts)
    if stream_issue is not None:
        discrepancies.append(stream_issue)
    for frag_issue in collect_dangling_fragment_issues(seg_buf, part_for_rec, prefix=prefix):
        discrepancies.append(frag_issue)
    pages: list[dict[str, Any]] = []
    is_sheet_fmt = fmt in ("xlsx", "xlsm", "xlsb", "ods", "xls", "doc")

    for pmsg in parts:
        pid = str(pmsg["part"])
        full_pid = f"{prefix}{pid}"
        locator = pmsg.get("locator") or {}
        part_path = str(locator.get("path") or "")
        recs = blocks_by_part.get(pid, [])
        is_worksheet = is_sheet_fmt and (pid.startswith("sheet") or locator.get("kind") == "worksheet")
        if is_worksheet:
            page_blocks = build_sheet_blocks(full_pid, recs, locator)
            w_mpt, h_mpt = _SHEET_A4_W_MPT, _SHEET_A4_H_MPT
        elif fmt == "docx":
            page_blocks = build_docx_blocks(full_pid, recs, part_path=part_path)
            w_mpt, h_mpt = _DOC_A4_W_MPT, _DOC_A4_H_MPT
        elif fmt == "rtf":
            page_blocks = build_rtf_blocks(full_pid, recs)
            w_mpt, h_mpt = _DOC_A4_W_MPT, _DOC_A4_H_MPT
        else:
            page_blocks = build_structured_blocks(full_pid, recs, discrepancies=discrepancies)
            w_mpt, h_mpt = _DOC_A4_W_MPT, _DOC_A4_H_MPT

        has_table_no_gap_cell = is_worksheet and any(b.get("role") == "table" for b in page_blocks) and not _sheet_has_gap_cell(page_blocks)
        for g_idx, reason in enumerate(gaps_by_part.get(pid, []), 1):
            if reason in gap_policy.informational_biff_reasons and has_table_no_gap_cell:
                continue
            page_blocks.append(gap_block(full_pid, reason, g_idx))
            discrepancies.append({"type": "reader_gap", "part": full_pid, "reason": reason})

        if not page_blocks and (not is_worksheet or part_path.endswith(".rels")):
            continue

        pages.append(
            {
                "page": len(pages) + 1,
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
    append_stream_gap_blocks(pages, stream_issue, discrepancies, prefix=prefix, make_gap_block=gap_block)
    discrepancies.extend(audit_native_completeness(fmt, parts, blocks_by_part, pages, prefix=prefix))
    return pages, discrepancies
