"""Block builders converting reader-worker records into reference-snapshot/1 pages."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
import json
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
from benchmarks.corpus.snapshot_sheet_builder import (
    _SHEET_A4_H_MPT,
    _SHEET_A4_W_MPT,
    build_sheet_blocks_zoned,
    col_to_idx as _col_to_idx,
    normalize_float_lexeme as _normalize_float_lexeme,
    parse_cell_ref as _parse_cell_ref,
    parse_merges as _parse_merges,
)


@dataclass(frozen=True)
class NativeGapPolicy:
    """Distinguish informational BIFF projection notices from true content-loss gaps."""

    informational_biff_reasons: frozenset[str] = frozenset({"biff_formula_projection", "biff_display"})


_DEFAULT_GAP_POLICY = NativeGapPolicy()

_DOC_A4_W_MPT = 595000
_DOC_A4_H_MPT = 842000
_MAX_STD_BLOCKS_PER_PART = 25000


def build_sheet_blocks(
    part_id: str,
    records: list[dict[str, Any]],
    locator: Mapping[str, Any],
) -> list[dict[str, Any]]:
    return build_sheet_blocks_zoned(part_id, records, locator, fallback_structured=build_structured_blocks)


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
                "visibility": "hidden",
                "criticality": "context",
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
        is_ext_link = rec.get("kind") == "external_link_target"
        blocks.append(
            {
                "block_id": f"{part_id}:b{idx}",
                "role": "paragraph",
                "bbox": [20000, y, _DOC_A4_W_MPT - 20000, y + 10000],
                "text": text,
                "visibility": "hidden" if is_ext_link else "visible",
                "criticality": "context" if is_ext_link else ("critical" if _parse_decimal(text) is not None else "normal"),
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
