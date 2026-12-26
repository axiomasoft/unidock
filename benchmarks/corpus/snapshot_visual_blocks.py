"""Pure assembly helpers converting local.observe() rows into clean reference-snapshot/1 blocks."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
import re
from typing import Any

from adapters.ocr.layout.geometry import device, pt

_NUM_RE = re.compile(r"^[+-]?(?:[0-9]+|[0-9]{1,3}(?:[\s\u00a0\u202f][0-9]{3})+)(?:[.,][0-9]+)?$")
_DASH_TOKENS = frozenset({"-", "–", "—", "―", "−"})
_MIN_SEAL_AREA_RATIO = 0.0005


def poly_bbox_mpt(poly: Sequence[Sequence[float]] | None) -> list[float]:
    if not poly:
        return [0.0, 0.0, 100000.0, 20000.0]
    xs = [float(p[0]) for p in poly]
    ys = [float(p[1]) for p in poly]
    return [min(xs), min(ys), max(xs), max(ys)]


def _parse_crop(raw_crop: Any) -> list[float] | None:
    if not isinstance(raw_crop, Sequence) or isinstance(raw_crop, (str, bytes)) or len(raw_crop) != 4:
        return None
    try:
        vals = [float(v) for v in raw_crop]
    except (TypeError, ValueError):
        return None
    if vals[0] == vals[2] or vals[1] == vals[3]:
        return None
    return vals


def pdf_mpt_poly_to_visual_bbox(
    poly: Sequence[Sequence[float]] | None,
    *,
    crop: list[float] | None,
    unit: float,
    rotate: int,
    w_mpt: float,
    h_mpt: float,
) -> list[float]:
    """Project PDF user-space polygon (mpt, Y-up) into visual top-down bbox (mpt, Y-down)."""
    if not poly:
        return [0.0, 0.0, min(w_mpt, 100000.0), min(h_mpt, 20000.0)]
    if crop is None:
        return poly_bbox_mpt(poly)
    rot = rotate % 360
    if rot not in (0, 90, 180, 270):
        rot = 0
    geo = {"media": crop, "crop": crop, "unit": unit if unit > 0 else 1.0, "rotate": rot}
    _, mat = device(geo, 72)
    vis_pts = [pt(mat, (float(p[0]) / 1000.0, float(p[1]) / 1000.0)) for p in poly]
    xs = [max(0.0, min(w_mpt, vx * 1000.0)) for vx, _ in vis_pts]
    ys = [max(0.0, min(h_mpt, vy * 1000.0)) for _, vy in vis_pts]
    x0, x1 = min(xs), max(xs)
    y0, y1 = min(ys), max(ys)
    return [round(x0, 2), round(y0, 2), round(max(x0, x1), 2), round(max(y0, y1), 2)]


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


def _horiz_overlap_ratio(a: Sequence[float], b: Sequence[float]) -> float:
    ov = min(a[2], b[2]) - max(a[0], b[0])
    if ov <= 0:
        return 0.0
    denom = max(1.0, min(a[2] - a[0], b[2] - b[0]))
    return ov / denom


def _group_ocr_lines(
    line_items: list[tuple[str, list[float]]],
    *,
    w_mpt: float,
) -> list[list[tuple[str, list[float]]]]:
    """Group OCR lines geometrically into cohesive blocks, splitting large gaps & disjoint columns."""
    if not line_items:
        return []
    ordered = sorted(line_items, key=lambda it: (it[1][1], it[1][0]))
    heights = sorted(max(1.0, bb[3] - bb[1]) for _, bb in ordered)
    h_med = heights[len(heights) // 2]
    max_split_gap = max(1.6 * h_med, 14000.0)
    tight_merge_gap = 1.2 * h_med
    col_gap_limit = 0.08 * max(1.0, w_mpt)

    groups: list[list[tuple[str, list[float]]]] = [[ordered[0]]]
    group_boxes: list[list[float]] = [list(ordered[0][1])]
    for txt, bb in ordered[1:]:
        best_idx = -1
        best_dist = float("inf")
        for gi in range(len(groups) - 1, -1, -1):
            gb = group_boxes[gi]
            dy = bb[1] - gb[3]
            if dy > max_split_gap:
                break
            ov_ratio = _horiz_overlap_ratio(gb, bb)
            h_gap = max(0.0, max(gb[0] - bb[2], bb[0] - gb[2]))
            if ov_ratio == 0.0 and h_gap > col_gap_limit:
                continue
            if dy <= tight_merge_gap and (ov_ratio >= 0.35 or h_gap <= col_gap_limit):
                if abs(dy) < best_dist:
                    best_dist = abs(dy)
                    best_idx = gi
        if best_idx >= 0:
            groups[best_idx].append((txt, bb))
            group_boxes[best_idx] = union_bbox([group_boxes[best_idx], bb], group_boxes[best_idx])
        else:
            groups.append([(txt, bb)])
            group_boxes.append(list(bb))
    # Order lines inside each group top-to-bottom, left-to-right.
    for grp in groups:
        grp.sort(key=lambda it: (it[1][1], it[1][0]))
    return groups


def _join_block_lines(line_items: Sequence[tuple[str, list[float]]]) -> str:
    """Join same-baseline fragments with space and vertically separate rows with newline."""
    rows: list[list[tuple[str, list[float]]]] = []
    for txt, bb in sorted(line_items, key=lambda it: (0.5 * (it[1][1] + it[1][3]), it[1][0])):
        if rows:
            ref = rows[-1][0][1]
            v_ov = min(ref[3], bb[3]) - max(ref[1], bb[1])
            min_h = max(1.0, min(ref[3] - ref[1], bb[3] - bb[1]))
            if v_ov >= 0.5 * min_h:
                rows[-1].append((txt, bb))
                continue
        rows.append([(txt, bb)])
    lines_out: list[str] = []
    for row in rows:
        row.sort(key=lambda it: it[1][0])
        lines_out.append(" ".join(t for t, _ in row))
    return "\n".join(lines_out).strip()


def _assign_block_role(bbox: Sequence[float], text: str, *, w_mpt: float, h_mpt: float, h_med: float) -> str:
    """Neutral geometric role classifier (zero domain lexemes)."""
    bh = max(0.0, bbox[3] - bbox[1])
    center_x = 0.5 * (bbox[0] + bbox[2])
    centered = abs(center_x - 0.5 * w_mpt) <= 0.18 * w_mpt
    alpha_count = sum(1 for ch in text if ch.isalpha())
    if bbox[3] <= h_mpt * 0.12 and len(text) <= 160:
        return "header"
    if bbox[0] >= w_mpt * 0.50 and bbox[3] <= h_mpt * 0.22 and len(text) <= 220:
        return "header"
    if (
        bbox[1] < h_mpt * 0.25
        and (centered or bh >= 1.25 * h_med)
        and len(text) <= 180
        and "\n" not in text
        and (not _has_numeric_value(text) or alpha_count >= 4)
    ):
        return "title"
    if bbox[1] >= h_mpt * 0.92:
        return "footnote"
    return "paragraph"


def _has_numeric_value(text: str) -> bool:
    for tok in re.split(r"[\s;:()\[\]]+", text or ""):
        if not tok:
            continue
        _, is_num = classify_cell_decimal(tok)
        if is_num:
            return True
    return False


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

    # 1. Tables with real rows/columns/span/readings and tight visual union bbox.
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

    # 2. Prefer high-DPI prepared OCR over 72-DPI preview pass; skip lines inside emitted tables.
    ocr_lines = [r for r in rows if r.get("kind") == "line" and r.get("profile") == "prepared"]
    if not ocr_lines:
        ocr_lines = [r for r in rows if r.get("kind") == "line" and r.get("profile") == "ocr"]

    table_boxes = [b["bbox"] for b in blocks if b.get("role") == "table"]

    def _inside_table(bb: Sequence[float]) -> bool:
        area = max(0.0, bb[2] - bb[0]) * max(0.0, bb[3] - bb[1])
        if area <= 0.0:
            return False
        for tb in table_boxes:
            ix = max(0.0, min(bb[2], tb[2]) - max(bb[0], tb[0]))
            iy = max(0.0, min(bb[3], tb[3]) - max(bb[1], tb[1]))
            if (ix * iy) / area >= 0.60:
                return True
        return False

    raw_line_items: list[tuple[str, list[float]]] = []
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
        # Drop graphic/solid-fill OCR hallucinations (absurd height or isolated punctuation dust).
        if (bb[3] - bb[1]) > 0.20 * h_mpt:
            continue
        if len(txt) <= 3 and not any(ch.isalnum() for ch in txt):
            continue
        if table_boxes and _inside_table(bb):
            continue
        raw_line_items.append((txt, bb))

    line_heights = sorted(max(1.0, bb[3] - bb[1]) for _, bb in raw_line_items)
    h_med = line_heights[len(line_heights) // 2] if line_heights else 10000.0
    grouped_blocks = _group_ocr_lines(raw_line_items, w_mpt=w_mpt)

    ocr_blocks_emitted = 0
    for b_idx, line_items in enumerate(grouped_blocks, 1):
        merged_text = _join_block_lines(line_items)
        merged_bbox = union_bbox([bb for _, bb in line_items], [0.0, 0.0, w_mpt, h_mpt])
        role = _assign_block_role(merged_bbox, merged_text, w_mpt=w_mpt, h_mpt=h_mpt, h_med=h_med)
        vstate, _ = classify_cell_decimal(merged_text)
        if role == "footnote":
            crit = "context"
        else:
            crit = "critical" if _has_numeric_value(merged_text) else "normal"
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

    # 3. Native text: skip duplicate full-page visible lines when text layer is suspicious & OCR succeeded.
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

    # 4. Seals (secondary area guard) and explicit unresolved gaps.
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
    table_union = union_bbox(table_boxes, [0.0, 0.0, min(w_mpt, 100000.0), min(h_mpt, 20000.0)]) if table_boxes else [0.0, 0.0, min(w_mpt, 100000.0), min(h_mpt, 20000.0)]
    g_idx = 0
    for gap in gaps:
        if gap == "suspicious_text_layer" and has_ocr_output:
            continue
        g_idx += 1
        g_bbox = list(table_union) if gap == "degraded_grid" else [0.0, 0.0, min(w_mpt, 100000.0), min(h_mpt, 20000.0)]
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
