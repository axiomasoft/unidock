"""Pure assembly helpers converting local.observe() rows into clean reference-snapshot/1 blocks."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
import re
from typing import Any

_NUM_RE = re.compile(r"^[+-]?(?:[0-9]+|[0-9]{1,3}(?:[\s\u00a0\u202f][0-9]{3})+)(?:[.,][0-9]+)?$")
_DASH_TOKENS = frozenset({"-", "–", "—", "―", "−"})


def poly_bbox_mpt(poly: Sequence[Sequence[float]] | None) -> list[float]:
    if not poly:
        return [0.0, 0.0, 100000.0, 20000.0]
    xs = [float(p[0]) for p in poly]
    ys = [float(p[1]) for p in poly]
    return [min(xs), min(ys), max(xs), max(ys)]


def union_bbox(boxes: Sequence[Sequence[float]], fallback: list[float]) -> list[float]:
    valid = [b for b in boxes if len(b) == 4 and b[2] >= b[0] and b[3] >= b[1]]
    if not valid:
        return list(fallback)
    return [
        round(min(b[0] for b in valid), 2),
        round(min(b[1] for b in valid), 2),
        round(max(b[2] for b in valid), 2),
        round(max(b[3] for b in valid), 2),
    ]


def classify_cell_decimal(text: str) -> tuple[str, bool]:
    """Return exact (value_state, is_critical_numeric) using Decimal (no float)."""
    s = (text or "").strip()
    if not s:
        return "empty", False
    if s in _DASH_TOKENS:
        return "absent", False
    norm = s.replace("\u00a0", " ").replace("\u202f", " ").replace("−", "-")
    if _NUM_RE.fullmatch(norm):
        try:
            val = Decimal(norm.replace(" ", "").replace(",", "."))
        except InvalidOperation:
            return "present", False
        if val.is_finite():
            return ("zero" if val == Decimal("0") else "present"), True
    return "present", False


def extract_cell_reading(cell_row: Mapping[str, Any]) -> tuple[str, list[int]]:
    """Read local.observe() cell `readings` (preferring prepared -> ocr -> first)."""
    readings = cell_row.get("readings")
    chosen: Mapping[str, Any] | None = None
    if isinstance(readings, Mapping) and readings:
        for key in ("prepared", "ocr"):
            cand = readings.get(key)
            if isinstance(cand, Mapping):
                chosen = cand
                break
        if chosen is None:
            for cand in readings.values():
                if isinstance(cand, Mapping):
                    chosen = cand
                    break
    if chosen is not None:
        text = str(chosen.get("text") or "").strip()
        w_ids = [int(w) for w in (chosen.get("words") or ()) if isinstance(w, int)]
        return text, w_ids
    fallback_text = str(cell_row.get("text") or cell_row.get("combined") or "").strip()
    return fallback_text, []


def assemble_pdf_page_blocks(
    rows: Sequence[Mapping[str, Any]],
    *,
    page_no: int,
    w_mpt: float,
    h_mpt: float,
) -> list[dict[str, Any]]:
    """Assemble table cells, deduplicated OCR paragraphs, seals, native text, and gaps."""
    region = rows[0] if rows else {}
    gaps = [str(g) for g in (region.get("gaps") or ())]
    suspicious_native = "suspicious_text_layer" in gaps

    words_by_row: dict[int, Mapping[str, Any]] = {}
    for idx, r in enumerate(rows, 1):
        if r.get("kind") == "word":
            words_by_row[idx] = r

    cells_by_table: dict[int, list[Mapping[str, Any]]] = {}
    current_table_idx = -1
    native_visible: list[Mapping[str, Any]] = []
    native_hidden: list[Mapping[str, Any]] = []
    seals: list[Mapping[str, Any]] = []

    for r in rows[1:]:
        kind = r.get("kind")
        if kind == "native":
            if str(r.get("layer") or "visible") == "hidden":
                native_hidden.append(r)
            else:
                native_visible.append(r)
        elif kind == "table":
            current_table_idx += 1
            cells_by_table[current_table_idx] = []
        elif kind == "cell" and current_table_idx >= 0:
            cells_by_table[current_table_idx].append(r)
        elif kind == "seal":
            seals.append(r)

    blocks: list[dict[str, Any]] = []
    consumed_word_ids: set[int] = set()

    # 1. Tables with real rows/columns/span/readings and tight union bbox.
    for t_idx, t_cells in cells_by_table.items():
        tbl_cells: list[dict[str, Any]] = []
        cell_boxes: list[list[float]] = []
        max_r = 0
        max_c = 0
        for c_item in t_cells:
            rows_pair = c_item.get("rows")
            cols_pair = c_item.get("columns")
            if isinstance(rows_pair, Sequence) and len(rows_pair) == 2:
                rr = int(rows_pair[0])
                rowspan = max(1, int(rows_pair[1]) - rr)
            else:
                rr = int(c_item.get("row", 0))
                rowspan = max(1, int(c_item.get("rowspan", 1)))
            if isinstance(cols_pair, Sequence) and len(cols_pair) == 2:
                cc = int(cols_pair[0])
                colspan = max(1, int(cols_pair[1]) - cc)
            else:
                cc = int(c_item.get("col", 0))
                colspan = max(1, int(c_item.get("colspan", 1)))

            text, w_ids = extract_cell_reading(c_item)
            consumed_word_ids.update(w_ids)
            bb = poly_bbox_mpt(c_item.get("pdf_mpt"))
            cell_boxes.append(bb)
            vstate, is_num = classify_cell_decimal(text)
            max_r = max(max_r, rr + rowspan)
            max_c = max(max_c, cc + colspan)
            cell_obj: dict[str, Any] = {
                "row": rr,
                "col": cc,
                "text": text,
                "bbox": bb,
                "value_state": vstate,
                "address_ref": f"page:{page_no}:table:{t_idx + 1}:r{rr}c{cc}",
            }
            if rowspan > 1:
                cell_obj["rowspan"] = rowspan
            if colspan > 1:
                cell_obj["colspan"] = colspan
            if is_num:
                cell_obj["critical"] = True
            tbl_cells.append(cell_obj)

        if tbl_cells:
            t_bbox = union_bbox(cell_boxes, [0.0, 0.0, w_mpt, h_mpt])
            blocks.append(
                {
                    "block_id": f"p{page_no}:tbl{t_idx + 1}",
                    "role": "table",
                    "bbox": t_bbox,
                    "pdf_mpt": t_bbox,
                    "text": f"table {max_r}x{max_c}",
                    "visibility": "visible",
                    "criticality": "critical",
                    "address_ref": f"page:{page_no}:table:{t_idx + 1}",
                    "table": {"rows": max_r, "cols": max_c, "cells": tbl_cells},
                }
            )

    # 2. Deduplicate OCR lines already consumed by tables and group by (block, paragraph).
    ocr_lines = [r for r in rows if r.get("kind") == "line" and r.get("profile") == "ocr"]
    if not ocr_lines:
        ocr_lines = [r for r in rows if r.get("kind") == "line" and r.get("profile") == "prepared"]

    grouped: dict[tuple[int, int], list[tuple[str, list[float]]]] = {}
    for ln in ocr_lines:
        w_ids = [int(wid) for wid in (ln.get("words") or ()) if int(wid) in words_by_row]
        if not w_ids:
            continue
        if consumed_word_ids:
            overlap = sum(1 for wid in w_ids if wid in consumed_word_ids)
            if overlap * 2 >= len(w_ids):
                continue
        txt = " ".join(str(words_by_row[wid]["text"]) for wid in w_ids).strip()
        if not txt:
            continue
        pts = [pt for wid in w_ids for pt in (words_by_row[wid].get("pdf_mpt") or ())]
        bb = poly_bbox_mpt(pts)
        key = (int(ln.get("block", 0)), int(ln.get("paragraph", 0)))
        grouped.setdefault(key, []).append((txt, bb))

    ocr_blocks_emitted = 0
    for b_idx, (_key, line_items) in enumerate(sorted(grouped.items()), 1):
        merged_text = "\n".join(txt for txt, _ in line_items).strip()
        merged_bbox = union_bbox([bb for _, bb in line_items], [0.0, 0.0, w_mpt, h_mpt])
        role = "header" if (merged_bbox[3] <= h_mpt * 0.10 and len(merged_text) <= 120) else "paragraph"
        blocks.append(
            {
                "block_id": f"p{page_no}:ocr{b_idx}",
                "role": role,
                "bbox": merged_bbox,
                "pdf_mpt": merged_bbox,
                "text": merged_text,
                "visibility": "visible",
                "criticality": "normal",
                "address_ref": f"page:{page_no}:ocr:{b_idx}",
            }
        )
        ocr_blocks_emitted += 1

    # 3. Native text: skip duplicate full-page visible lines when text layer is suspicious & OCR succeeded.
    if not (suspicious_native and ocr_blocks_emitted > 0):
        for r in native_visible:
            blocks.append(
                {
                    "block_id": f"p{page_no}:native{r.get('number', len(blocks) + 1)}",
                    "role": "paragraph",
                    "bbox": [0.0, 0.0, w_mpt, h_mpt],
                    "text": str(r.get("text") or ""),
                    "visibility": "visible",
                    "criticality": "normal",
                    "address_ref": f"page:{page_no}:native:{r.get('number', 0)}",
                }
            )
    for r in native_hidden:
        blocks.append(
            {
                "block_id": f"p{page_no}:hidden{r.get('number', len(blocks) + 1)}",
                "role": "paragraph",
                "bbox": [0.0, 0.0, w_mpt, h_mpt],
                "text": str(r.get("text") or ""),
                "visibility": "hidden",
                "criticality": "normal",
                "address_ref": f"page:{page_no}:hidden:{r.get('number', 0)}",
            }
        )

    # 4. Seals and explicit gaps.
    for s_idx, r in enumerate(seals, 1):
        bb = poly_bbox_mpt(r.get("pdf_mpt"))
        blocks.append(
            {
                "block_id": f"p{page_no}:seal{s_idx}",
                "role": "stamp",
                "bbox": bb,
                "pdf_mpt": bb,
                "text": f"seal:{r.get('chromatic_ratio', 0)}",
                "visibility": "visible",
                "criticality": "context",
                "address_ref": f"page:{page_no}:seal:{s_idx}",
            }
        )
    for g_idx, gap in enumerate(gaps, 1):
        blocks.append(
            {
                "block_id": f"p{page_no}:gap{g_idx}",
                "role": "unreadable",
                "bbox": [0.0, 0.0, 100000.0, 20000.0],
                "text": f"gap:{gap}",
                "visibility": "visible",
                "criticality": "normal",
                "value_state": "gap",
                "address_ref": f"page:{page_no}:gap:{g_idx}",
            }
        )
    return blocks
