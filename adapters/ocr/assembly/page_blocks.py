"""Pure page block assembly converting OCR observation records into reference-snapshot/1 blocks."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import re
from typing import Any

from adapters.common.bbox import horiz_overlap_ratio as _horiz_overlap_ratio, poly_bbox_mpt, union_bbox
from adapters.common.numeric import DASH_TOKENS as _DASH_TOKENS, classify_value_state
from adapters.ocr.arbitration.reading_arbiter import ReadingArbiter
from adapters.ocr.assembly.config import AssemblyPolicy
from adapters.ocr.contracts import ObservationWireCodec
from adapters.ocr.geometry.affine import device, pt

_DEFAULT_ARBITER = ReadingArbiter()
_DEFAULT_POLICY = AssemblyPolicy()


@dataclass(frozen=True)
class _RegionContext:
    page_no: int
    w_mpt: float
    h_mpt: float
    gaps: list[str]
    suspicious_native: bool
    crop: list[float] | None
    unit: float
    rotate: int
    corr_cw: int
    words_by_row: dict[int, Mapping[str, Any]]
    cells_by_table: dict[int, list[Mapping[str, Any]]]
    native_visible: list[Mapping[str, Any]]
    native_hidden: list[Mapping[str, Any]]
    seals: list[Mapping[str, Any]]

    def project(self, poly: Sequence[Sequence[float]] | None) -> list[float]:
        return pdf_mpt_poly_to_visual_bbox(
            poly, crop=self.crop, unit=self.unit, rotate=self.rotate, w_mpt=self.w_mpt, h_mpt=self.h_mpt
        )


def _parse_crop(raw_crop: Any) -> list[float] | None:
    if not isinstance(raw_crop, Sequence) or isinstance(raw_crop, (str, bytes)) or len(raw_crop) != 4:
        return None
    try:
        vals = [float(v) for v in raw_crop]
    except (TypeError, ValueError):
        return None
    return None if (vals[0] == vals[2] or vals[1] == vals[3]) else vals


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
    rot = rot if rot in (0, 90, 180, 270) else 0
    geo = {"media": crop, "crop": crop, "unit": unit if unit > 0 else 1.0, "rotate": rot}
    _, mat = device(geo, 72)
    vis_pts = [pt(mat, (float(p[0]) / 1000.0, float(p[1]) / 1000.0)) for p in poly]
    xs = [max(0.0, min(w_mpt, vx * 1000.0)) for vx, _ in vis_pts]
    ys = [max(0.0, min(h_mpt, vy * 1000.0)) for _, vy in vis_pts]
    x0, x1 = min(xs), max(xs)
    y0, y1 = min(ys), max(ys)
    return [round(x0, 2), round(y0, 2), round(max(x0, x1), 2), round(max(y0, y1), 2)]


def classify_cell_decimal(text: str) -> tuple[str, bool]:
    """Return exact (value_state, is_critical_numeric) using Decimal (no float)."""
    state, is_num, _val = classify_value_state(text)
    return state, is_num


def to_upright_bbox(
    bbox: Sequence[float],
    *,
    w_mpt: float,
    h_mpt: float,
    corr_cw: int,
) -> tuple[list[float], float, float]:
    """Rotate a visual bbox into upright reading space for line grouping & role classification."""
    x0, y0, x1, y1 = (float(v) for v in bbox)
    rot = corr_cw % 360
    if rot == 270:
        return [y0, w_mpt - x1, y1, w_mpt - x0], h_mpt, w_mpt
    if rot == 90:
        return [h_mpt - y1, x0, h_mpt - y0, x1], h_mpt, w_mpt
    if rot == 180:
        return [w_mpt - x1, h_mpt - y1, w_mpt - x0, h_mpt - y0], w_mpt, h_mpt
    return [x0, y0, x1, y1], w_mpt, h_mpt


def extract_cell_reading(
    cell_row: Mapping[str, Any],
    *,
    arbiter: ReadingArbiter = _DEFAULT_ARBITER,
) -> tuple[str, list[int]]:
    """Select winning cell text and word IDs via unified ReadingArbiter."""
    arb = arbiter.arbitrate(cell_row)
    merged = ObservationWireCodec.merged_cell_readings(cell_row)
    chosen = merged.get(arb.winner) if arb.winner else None
    if isinstance(chosen, Mapping):
        w_ids = [int(w) for w in (chosen.get("words") or ()) if isinstance(w, int)]
        return arb.text, w_ids
    return arb.text, []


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
            if dy <= tight_merge_gap and (ov_ratio >= 0.35 or h_gap <= col_gap_limit) and abs(dy) < best_dist:
                best_dist = abs(dy)
                best_idx = gi
        if best_idx >= 0:
            groups[best_idx].append((txt, bb))
            group_boxes[best_idx] = union_bbox([group_boxes[best_idx], bb], group_boxes[best_idx])
        else:
            groups.append([(txt, bb)])
            group_boxes.append(list(bb))
    for grp in groups:
        grp.sort(key=lambda it: (it[1][1], it[1][0]))
    return groups


def _join_block_lines(line_items: Sequence[tuple[str, list[float]]]) -> str:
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
    return "\n".join(" ".join(t for t, _ in sorted(row, key=lambda it: it[1][0])) for row in rows).strip()


def _has_numeric_value(text: str) -> bool:
    for tok in re.split(r"[\s;:()\[\]]+", text or ""):
        if tok and classify_cell_decimal(tok)[1]:
            return True
    return False


def _assign_block_role(bbox: Sequence[float], text: str, *, w_mpt: float, h_mpt: float, h_med: float) -> str:
    bh = max(0.0, bbox[3] - bbox[1])
    centered = abs(0.5 * (bbox[0] + bbox[2]) - 0.5 * w_mpt) <= 0.18 * w_mpt
    alpha_count = sum(1 for ch in text if ch.isalpha())
    if bbox[3] <= h_mpt * 0.12 and len(text) <= 160:
        return "header"
    if bbox[0] >= w_mpt * 0.50 and bbox[3] <= h_mpt * 0.22 and len(text) <= 220:
        return "header"
    if bbox[1] < h_mpt * 0.25 and (centered or bh >= 1.25 * h_med) and len(text) <= 180 and "\n" not in text and (not _has_numeric_value(text) or alpha_count >= 4):
        return "title"
    return "footnote" if bbox[1] >= h_mpt * 0.92 else "paragraph"


def _extract_region_context(rows: Sequence[Mapping[str, Any]], *, page_no: int, w_mpt: float, h_mpt: float) -> _RegionContext:
    region = rows[0] if rows else {}
    gaps = list(dict.fromkeys(str(g) for g in (region.get("gaps") or ())))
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
    raw_corr = (profiles.get("prepared") or profiles.get("ocr") or {}).get("correction") if isinstance(profiles, Mapping) else None
    corr_cw = int(raw_corr) % 360 if raw_corr in (0, 90, 180, 270) else 0
    words_by_row = {idx: r for idx, r in enumerate(rows, 1) if r.get("kind") == "word"}
    cells_by_table: dict[int, list[Mapping[str, Any]]] = {}
    native_visible: list[Mapping[str, Any]] = []
    native_hidden: list[Mapping[str, Any]] = []
    seals: list[Mapping[str, Any]] = []
    current_tid = -1
    for r in rows[1:]:
        kind = r.get("kind")
        if kind == "native":
            (native_hidden if str(r.get("layer") or "visible") == "hidden" else native_visible).append(r)
        elif kind == "table":
            current_tid += 1
            cells_by_table[current_tid] = []
        elif kind == "cell" and current_tid >= 0:
            cells_by_table[current_tid].append(r)
        elif kind == "seal":
            seals.append(r)
    return _RegionContext(
        page_no, w_mpt, h_mpt, gaps, "suspicious_text_layer" in gaps,
        crop, unit, rotate, corr_cw, words_by_row, cells_by_table,
        native_visible, native_hidden, seals,
    )


def _cell_span(c_item: Mapping[str, Any]) -> tuple[int, int, int, int]:
    rows_pair, cols_pair = c_item.get("rows"), c_item.get("columns")
    rr = int(rows_pair[0]) if isinstance(rows_pair, Sequence) and len(rows_pair) == 2 else int(c_item.get("row", 0))
    rs = max(1, int(rows_pair[1]) - rr) if isinstance(rows_pair, Sequence) and len(rows_pair) == 2 else max(1, int(c_item.get("rowspan", 1)))
    cc = int(cols_pair[0]) if isinstance(cols_pair, Sequence) and len(cols_pair) == 2 else int(c_item.get("col", 0))
    cs = max(1, int(cols_pair[1]) - cc) if isinstance(cols_pair, Sequence) and len(cols_pair) == 2 else max(1, int(c_item.get("colspan", 1)))
    return rr, rs, cc, cs


def _assemble_tables(ctx: _RegionContext, arbiter: ReadingArbiter) -> tuple[list[dict[str, Any]], set[int]]:
    blocks: list[dict[str, Any]] = []
    consumed: set[int] = set()
    for t_idx, t_cells in ctx.cells_by_table.items():
        tbl_cells: list[dict[str, Any]] = []
        cell_boxes: list[list[float]] = []
        max_r = max_c = 0
        for c_item in t_cells:
            rr, rs, cc, cs = _cell_span(c_item)
            text, w_ids = extract_cell_reading(c_item, arbiter=arbiter)
            consumed.update(w_ids)
            raw_readings = c_item.get("readings")
            if isinstance(raw_readings, Mapping):
                for rk in ("prepared", "ocr"):
                    rv = raw_readings.get(rk)
                    if isinstance(rv, Mapping):
                        consumed.update(int(w) for w in (rv.get("words") or ()) if isinstance(w, int))
            bb = ctx.project(c_item.get("pdf_mpt"))
            cell_boxes.append(bb)
            vstate, is_num = classify_cell_decimal(text)
            max_r, max_c = max(max_r, rr + rs), max(max_c, cc + cs)
            cell_obj: dict[str, Any] = {
                "row": rr, "col": cc, "text": text, "bbox": bb,
                "value_state": vstate, "address_ref": f"page:{ctx.page_no}:table:{t_idx + 1}:r{rr}c{cc}",
            }
            if rs > 1:
                cell_obj["rowspan"] = rs
            if cs > 1:
                cell_obj["colspan"] = cs
            if is_num:
                cell_obj["critical"] = True
            tbl_cells.append(cell_obj)
        if tbl_cells:
            t_bbox = union_bbox(cell_boxes, [0.0, 0.0, ctx.w_mpt, ctx.h_mpt])
            blocks.append({
                "block_id": f"p{ctx.page_no}:tbl{t_idx + 1}", "role": "table", "bbox": t_bbox,
                "pdf_mpt": t_bbox, "text": f"table {max_r}x{max_c}", "visibility": "visible",
                "criticality": "critical", "value_state": "present",
                "address_ref": f"page:{ctx.page_no}:table:{t_idx + 1}",
                "table": {"rows": max_r, "cols": max_c, "cells": tbl_cells},
            })
    return blocks, consumed


def _inside_any_table(bb: Sequence[float], table_boxes: Sequence[Sequence[float]], policy: AssemblyPolicy) -> bool:
    area = max(0.0, bb[2] - bb[0]) * max(0.0, bb[3] - bb[1])
    if area <= 0.0:
        return False
    total = 0.0
    for tb in table_boxes:
        inter = max(0.0, min(bb[2], tb[2]) - max(bb[0], tb[0])) * max(0.0, min(bb[3], tb[3]) - max(bb[1], tb[1]))
        if inter / area >= policy.table_overlap_single:
            return True
        total += inter
    return (total / area) >= policy.table_overlap_total


def _assemble_ocr_lines(
    rows: Sequence[Mapping[str, Any]],
    ctx: _RegionContext,
    consumed: set[int],
    table_boxes: Sequence[Sequence[float]],
    policy: AssemblyPolicy,
) -> list[dict[str, Any]]:
    ocr_lines = [r for r in rows if r.get("kind") == "line" and r.get("profile") == "prepared"]
    if not ocr_lines:
        ocr_lines = [r for r in rows if r.get("kind") == "line" and r.get("profile") == "ocr"]
    u_w, u_h = (ctx.h_mpt, ctx.w_mpt) if ctx.corr_cw in (90, 270) else (ctx.w_mpt, ctx.h_mpt)
    raw_items: list[tuple[str, list[float]]] = []
    upright_map: dict[tuple[float, float, float, float], list[float]] = {}
    for ln in ocr_lines:
        w_ids = [int(wid) for wid in (ln.get("words") or ()) if int(wid) in ctx.words_by_row]
        if not w_ids or (consumed and sum(1 for wid in w_ids if wid in consumed) * 2 >= len(w_ids)):
            continue
        txt = " ".join(str(ctx.words_by_row[wid]["text"]) for wid in w_ids).strip()
        if not txt or (len(txt) <= 3 and not any(ch.isalnum() for ch in txt)):
            continue
        bb = ctx.project([pt_xy for wid in w_ids for pt_xy in (ctx.words_by_row[wid].get("pdf_mpt") or ())])
        u_bb, _, _ = to_upright_bbox(bb, w_mpt=ctx.w_mpt, h_mpt=ctx.h_mpt, corr_cw=ctx.corr_cw)
        if (u_bb[3] - u_bb[1]) > policy.max_line_height_ratio * u_h or (table_boxes and _inside_any_table(bb, table_boxes, policy)):
            continue
        raw_items.append((txt, u_bb))
        upright_map[tuple(u_bb)] = bb
    heights = sorted(max(1.0, u_bb[3] - u_bb[1]) for _, u_bb in raw_items)
    h_med = heights[len(heights) // 2] if heights else 10000.0
    blocks: list[dict[str, Any]] = []
    for b_idx, line_items in enumerate(_group_ocr_lines(raw_items, w_mpt=u_w), 1):
        merged_text = _join_block_lines(line_items)
        u_bb = union_bbox([u for _, u in line_items], [0.0, 0.0, u_w, u_h])
        bb = union_bbox([upright_map.get(tuple(u), u) for _, u in line_items], [0.0, 0.0, ctx.w_mpt, ctx.h_mpt])
        role = _assign_block_role(u_bb, merged_text, w_mpt=u_w, h_mpt=u_h, h_med=h_med)
        vstate, _ = classify_cell_decimal(merged_text)
        crit = "context" if role == "footnote" else ("critical" if _has_numeric_value(merged_text) else "normal")
        blocks.append({
            "block_id": f"p{ctx.page_no}:ocr{b_idx}", "role": role, "bbox": bb, "pdf_mpt": bb,
            "text": merged_text, "visibility": "visible", "criticality": crit,
            "value_state": vstate, "address_ref": f"page:{ctx.page_no}:ocr:{b_idx}",
        })
    return blocks


def _assemble_native_and_seals(
    ctx: _RegionContext, *, has_ocr_output: bool, block_offset: int, policy: AssemblyPolicy
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not (ctx.suspicious_native and has_ocr_output):
        for r in ctx.native_visible:
            ntext = str(r.get("text") or "")
            out.append({
                "block_id": f"p{ctx.page_no}:native{r.get('number', block_offset + len(out) + 1)}",
                "role": "paragraph", "bbox": [0.0, 0.0, ctx.w_mpt, ctx.h_mpt], "text": ntext,
                "visibility": "visible", "criticality": "normal",
                "value_state": "present" if ntext.strip() else "empty",
                "address_ref": f"page:{ctx.page_no}:native:{r.get('number', 0)}",
            })
    for r in ctx.native_hidden:
        htext = str(r.get("text") or "")
        out.append({
            "block_id": f"p{ctx.page_no}:hidden{r.get('number', block_offset + len(out) + 1)}",
            "role": "paragraph", "bbox": [0.0, 0.0, ctx.w_mpt, ctx.h_mpt], "text": htext,
            "visibility": "hidden", "criticality": "normal",
            "value_state": "present" if htext.strip() else "empty",
            "address_ref": f"page:{ctx.page_no}:hidden:{r.get('number', 0)}",
        })
    page_area = max(1.0, ctx.w_mpt * ctx.h_mpt)
    s_idx = 0
    for r in ctx.seals:
        bb = ctx.project(r.get("pdf_mpt"))
        if ctx.crop is not None and max(0.0, (bb[2] - bb[0]) * (bb[3] - bb[1])) < page_area * policy.min_seal_area_ratio:
            continue
        s_idx += 1
        out.append({
            "block_id": f"p{ctx.page_no}:seal{s_idx}", "role": "stamp", "bbox": bb, "pdf_mpt": bb,
            "text": f"seal:{r.get('chromatic_ratio', 0)}", "visibility": "visible",
            "criticality": "context", "value_state": "present",
            "address_ref": f"page:{ctx.page_no}:seal:{s_idx}",
        })
    return out


def _assemble_gaps(ctx: _RegionContext, table_boxes: Sequence[Sequence[float]], *, has_ocr_output: bool) -> list[dict[str, Any]]:
    fallback = [0.0, 0.0, min(ctx.w_mpt, 100000.0), min(ctx.h_mpt, 20000.0)]
    table_union = union_bbox(table_boxes, fallback) if table_boxes else fallback
    out: list[dict[str, Any]] = []
    for gap in ctx.gaps:
        if gap == "suspicious_text_layer" and has_ocr_output:
            continue
        idx = len(out) + 1
        out.append({
            "block_id": f"p{ctx.page_no}:gap{idx}", "role": "unreadable",
            "bbox": list(table_union) if gap == "degraded_grid" else list(fallback),
            "text": f"gap:{gap}", "visibility": "visible", "criticality": "normal",
            "value_state": "gap", "address_ref": f"page:{ctx.page_no}:gap:{idx}",
        })
    return out


def assemble_pdf_page_blocks(
    rows: Sequence[Mapping[str, Any]],
    *,
    page_no: int,
    w_mpt: float,
    h_mpt: float,
    policy: AssemblyPolicy = _DEFAULT_POLICY,
    arbiter: ReadingArbiter = _DEFAULT_ARBITER,
) -> list[dict[str, Any]]:
    """Assemble table cells, grouped OCR blocks, seals, native text, and gaps."""
    ctx = _extract_region_context(rows, page_no=page_no, w_mpt=w_mpt, h_mpt=h_mpt)
    blocks, consumed = _assemble_tables(ctx, arbiter)
    table_boxes = [b["bbox"] for b in blocks if b.get("role") == "table"]
    ocr_blocks = _assemble_ocr_lines(rows, ctx, consumed, table_boxes, policy)
    blocks.extend(ocr_blocks)
    has_ocr_output = bool(ocr_blocks or table_boxes)
    blocks.extend(_assemble_native_and_seals(ctx, has_ocr_output=has_ocr_output, block_offset=len(blocks), policy=policy))
    blocks.extend(_assemble_gaps(ctx, table_boxes, has_ocr_output=has_ocr_output))
    return blocks


__all__ = [
    "_DASH_TOKENS",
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
    "to_upright_bbox",
    "union_bbox",
]
