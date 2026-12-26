"""Pure assembly helpers converting local.observe() rows into clean reference-snapshot/1 blocks."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from benchmarks.corpus.snapshot_visual_geom import (
    _DASH_TOKENS,
    _NUM_RE,
    _assign_block_role,
    _group_ocr_lines,
    _has_numeric_value,
    _horiz_overlap_ratio,
    _join_block_lines,
    _parse_crop,
    classify_cell_decimal,
    extract_cell_reading,
    pdf_mpt_poly_to_visual_bbox,
    poly_bbox_mpt,
    to_upright_bbox,
    union_bbox,
)

_MIN_SEAL_AREA_RATIO = 0.0005


def assemble_pdf_page_blocks(
    rows: Sequence[Mapping[str, Any]],
    *,
    page_no: int,
    w_mpt: float,
    h_mpt: float,
) -> list[dict[str, Any]]:
    """Assemble table cells, geometrically grouped OCR blocks, seals, native text, and gaps."""
    region = rows[0] if rows else {}
    gaps = list(dict.fromkeys(str(g) for g in (region.get("gaps") or ())))
    suspicious_native = "suspicious_text_layer" in gaps
    crop = _parse_crop(region.get("crop"))
    try:
        unit = float(region.get("unit") or 1.0)
    except (TypeError, ValueError):
        unit = 1.0
    try:
        rotate = int(region.get("rotate") or 0) % 360
    except (TypeError, ValueError):
        rotate = 0
    profiles = region.get("profiles") if isinstance(region.get("profiles"), Mapping) else {}
    prep_prof = profiles.get("prepared") if isinstance(profiles.get("prepared"), Mapping) else None
    ocr_prof = profiles.get("ocr") if isinstance(profiles.get("ocr"), Mapping) else None
    raw_corr = (prep_prof or ocr_prof or {}).get("correction")
    corr_cw = int(raw_corr) % 360 if raw_corr in (0, 90, 180, 270) else 0

    def _proj(poly: Sequence[Sequence[float]] | None) -> list[float]:
        return pdf_mpt_poly_to_visual_bbox(poly, crop=crop, unit=unit, rotate=rotate, w_mpt=w_mpt, h_mpt=h_mpt)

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
    tables_emitted = 0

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
            # Always mark original prepared/ocr word IDs consumed so retry wins never leak raw lines.
            raw_readings = c_item.get("readings")
            if isinstance(raw_readings, Mapping):
                for rk in ("prepared", "ocr"):
                    rv = raw_readings.get(rk)
                    if isinstance(rv, Mapping):
                        consumed_word_ids.update(int(w) for w in (rv.get("words") or ()) if isinstance(w, int))
            bb = _proj(c_item.get("pdf_mpt"))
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
                    "value_state": "present",
                    "address_ref": f"page:{page_no}:table:{t_idx + 1}",
                    "table": {"rows": max_r, "cols": max_c, "cells": tbl_cells},
                }
            )
            tables_emitted += 1

    ocr_lines = [r for r in rows if r.get("kind") == "line" and r.get("profile") == "prepared"]
    if not ocr_lines:
        ocr_lines = [r for r in rows if r.get("kind") == "line" and r.get("profile") == "ocr"]

    table_boxes = [b["bbox"] for b in blocks if b.get("role") == "table"]

    def _inside_table(bb: Sequence[float]) -> bool:
        area = max(0.0, bb[2] - bb[0]) * max(0.0, bb[3] - bb[1])
        if area <= 0.0:
            return False
        total_inter = 0.0
        for tb in table_boxes:
            ix = max(0.0, min(bb[2], tb[2]) - max(bb[0], tb[0]))
            iy = max(0.0, min(bb[3], tb[3]) - max(bb[1], tb[1]))
            inter = ix * iy
            if inter / area >= 0.60:
                return True
            total_inter += inter
        return (total_inter / area) >= 0.55

    raw_line_items: list[tuple[str, list[float]]] = []
    upright_map: dict[tuple[float, float, float, float], list[float]] = {}
    u_w_mpt, u_h_mpt = (h_mpt, w_mpt) if corr_cw in (90, 270) else (w_mpt, h_mpt)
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
        pts = [pt_xy for wid in w_ids for pt_xy in (words_by_row[wid].get("pdf_mpt") or ())]
        bb = _proj(pts)
        u_bb, _, _ = to_upright_bbox(bb, w_mpt=w_mpt, h_mpt=h_mpt, corr_cw=corr_cw)
        if (u_bb[3] - u_bb[1]) > 0.20 * u_h_mpt:
            continue
        if len(txt) <= 3 and not any(ch.isalnum() for ch in txt):
            continue
        if table_boxes and _inside_table(bb):
            continue
        raw_line_items.append((txt, u_bb))
        upright_map[tuple(u_bb)] = bb

    line_heights = sorted(max(1.0, u_bb[3] - u_bb[1]) for _, u_bb in raw_line_items)
    h_med = line_heights[len(line_heights) // 2] if line_heights else 10000.0
    grouped_blocks = _group_ocr_lines(raw_line_items, w_mpt=u_w_mpt)

    ocr_blocks_emitted = 0
    for b_idx, line_items in enumerate(grouped_blocks, 1):
        merged_text = _join_block_lines(line_items)
        u_merged_bbox = union_bbox([u_bb for _, u_bb in line_items], [0.0, 0.0, u_w_mpt, u_h_mpt])
        raw_bbs = [upright_map.get(tuple(u_bb), u_bb) for _, u_bb in line_items]
        merged_bbox = union_bbox(raw_bbs, [0.0, 0.0, w_mpt, h_mpt])
        role = _assign_block_role(u_merged_bbox, merged_text, w_mpt=u_w_mpt, h_mpt=u_h_mpt, h_med=h_med)
        vstate, _ = classify_cell_decimal(merged_text)
        crit = "context" if role == "footnote" else ("critical" if _has_numeric_value(merged_text) else "normal")
        blocks.append(
            {
                "block_id": f"p{page_no}:ocr{b_idx}",
                "role": role,
                "bbox": merged_bbox,
                "pdf_mpt": merged_bbox,
                "text": merged_text,
                "visibility": "visible",
                "criticality": crit,
                "value_state": vstate,
                "address_ref": f"page:{page_no}:ocr:{b_idx}",
            }
        )
        ocr_blocks_emitted += 1

    if not (suspicious_native and (ocr_blocks_emitted > 0 or tables_emitted > 0)):
        for r in native_visible:
            ntext = str(r.get("text") or "")
            blocks.append(
                {
                    "block_id": f"p{page_no}:native{r.get('number', len(blocks) + 1)}",
                    "role": "paragraph",
                    "bbox": [0.0, 0.0, w_mpt, h_mpt],
                    "text": ntext,
                    "visibility": "visible",
                    "criticality": "normal",
                    "value_state": "present" if ntext.strip() else "empty",
                    "address_ref": f"page:{page_no}:native:{r.get('number', 0)}",
                }
            )
    for r in native_hidden:
        htext = str(r.get("text") or "")
        blocks.append(
            {
                "block_id": f"p{page_no}:hidden{r.get('number', len(blocks) + 1)}",
                "role": "paragraph",
                "bbox": [0.0, 0.0, w_mpt, h_mpt],
                "text": htext,
                "visibility": "hidden",
                "criticality": "normal",
                "value_state": "present" if htext.strip() else "empty",
                "address_ref": f"page:{page_no}:hidden:{r.get('number', 0)}",
            }
        )

    page_area = max(1.0, w_mpt * h_mpt)
    s_idx = 0
    for r in seals:
        bb = _proj(r.get("pdf_mpt"))
        s_area = max(0.0, (bb[2] - bb[0]) * (bb[3] - bb[1]))
        if crop is not None and s_area < page_area * _MIN_SEAL_AREA_RATIO:
            continue
        s_idx += 1
        blocks.append(
            {
                "block_id": f"p{page_no}:seal{s_idx}",
                "role": "stamp",
                "bbox": bb,
                "pdf_mpt": bb,
                "text": f"seal:{r.get('chromatic_ratio', 0)}",
                "visibility": "visible",
                "criticality": "context",
                "value_state": "present",
                "address_ref": f"page:{page_no}:seal:{s_idx}",
            }
        )
    has_ocr_output = ocr_blocks_emitted > 0 or tables_emitted > 0
    fallback_box = [0.0, 0.0, min(w_mpt, 100000.0), min(h_mpt, 20000.0)]
    table_union = union_bbox(table_boxes, fallback_box) if table_boxes else fallback_box
    g_idx = 0
    for gap in gaps:
        if gap == "suspicious_text_layer" and has_ocr_output:
            continue
        g_idx += 1
        g_bbox = list(table_union) if gap == "degraded_grid" else list(fallback_box)
        blocks.append(
            {
                "block_id": f"p{page_no}:gap{g_idx}",
                "role": "unreadable",
                "bbox": g_bbox,
                "text": f"gap:{gap}",
                "visibility": "visible",
                "criticality": "normal",
                "value_state": "gap",
                "address_ref": f"page:{page_no}:gap:{g_idx}",
            }
        )
    return blocks


__all__ = [
    "_DASH_TOKENS",
    "_MIN_SEAL_AREA_RATIO",
    "_NUM_RE",
    "_assign_block_role",
    "_group_ocr_lines",
    "_has_numeric_value",
    "_horiz_overlap_ratio",
    "_join_block_lines",
    "_parse_crop",
    "assemble_pdf_page_blocks",
    "classify_cell_decimal",
    "extract_cell_reading",
    "pdf_mpt_poly_to_visual_bbox",
    "poly_bbox_mpt",
    "union_bbox",
]
