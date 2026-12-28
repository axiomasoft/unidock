"""Pure page block assembly converting OCR observation records into reference-snapshot/1 blocks."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from adapters.ocr.arbitration.reading_arbiter import ReadingArbiter
from adapters.ocr.assembly.config import AssemblyPolicy
from adapters.ocr.assembly.page_blocks_geom import (
    _DASH_TOKENS,
    _assign_block_role,
    _group_ocr_lines,
    _has_numeric_value,
    _horiz_overlap_ratio,
    _join_block_lines,
    _parse_crop,
    classify_cell_decimal,
    compute_page_device_matrix,
    pdf_mpt_poly_to_visual_bbox,
    poly_bbox_mpt,
    to_upright_bbox,
    union_bbox,
)
from adapters.ocr.contracts import ObservationWireCodec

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
    device_matrix: tuple[float, float, float, float, float, float] | None
    words_by_row: dict[int, Mapping[str, Any]]
    cells_by_table: dict[int, list[Mapping[str, Any]]]
    native_visible: list[Mapping[str, Any]]
    native_hidden: list[Mapping[str, Any]]
    seals: list[Mapping[str, Any]]

    def project(self, poly: Sequence[Sequence[float]] | None) -> list[float]:
        return pdf_mpt_poly_to_visual_bbox(
            poly,
            crop=self.crop,
            unit=self.unit,
            rotate=self.rotate,
            w_mpt=self.w_mpt,
            h_mpt=self.h_mpt,
            device_matrix=self.device_matrix,
        )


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


def _extract_region_context(
    rows: Sequence[Mapping[str, Any]], *, page_no: int, w_mpt: float, h_mpt: float
) -> _RegionContext:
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
    raw_corr = (
        (profiles.get("prepared") or profiles.get("ocr") or {}).get("correction")
        if isinstance(profiles, Mapping)
        else None
    )
    corr_cw = int(raw_corr) % 360 if raw_corr in (0, 90, 180, 270) else 0
    dev_mat = compute_page_device_matrix(crop, unit=unit, rotate=rotate)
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
        page_no,
        w_mpt,
        h_mpt,
        gaps,
        "suspicious_text_layer" in gaps,
        crop,
        unit,
        rotate,
        corr_cw,
        dev_mat,
        words_by_row,
        cells_by_table,
        native_visible,
        native_hidden,
        seals,
    )


def _cell_span(c_item: Mapping[str, Any]) -> tuple[int, int, int, int]:
    rows_pair, cols_pair = c_item.get("rows"), c_item.get("columns")
    rr = int(rows_pair[0]) if isinstance(rows_pair, Sequence) and len(rows_pair) == 2 else int(c_item.get("row", 0))
    rs = (
        max(1, int(rows_pair[1]) - rr)
        if isinstance(rows_pair, Sequence) and len(rows_pair) == 2
        else max(1, int(c_item.get("rowspan", 1)))
    )
    cc = int(cols_pair[0]) if isinstance(cols_pair, Sequence) and len(cols_pair) == 2 else int(c_item.get("col", 0))
    cs = (
        max(1, int(cols_pair[1]) - cc)
        if isinstance(cols_pair, Sequence) and len(cols_pair) == 2
        else max(1, int(c_item.get("colspan", 1)))
    )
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
                "row": rr,
                "col": cc,
                "text": text,
                "bbox": bb,
                "value_state": vstate,
                "address_ref": f"page:{ctx.page_no}:table:{t_idx + 1}:r{rr}c{cc}",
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
            blocks.append(
                {
                    "block_id": f"p{ctx.page_no}:tbl{t_idx + 1}",
                    "role": "table",
                    "bbox": t_bbox,
                    "pdf_mpt": t_bbox,
                    "text": f"table {max_r}x{max_c}",
                    "visibility": "visible",
                    "criticality": "critical",
                    "value_state": "present",
                    "address_ref": f"page:{ctx.page_no}:table:{t_idx + 1}",
                    "table": {"rows": max_r, "cols": max_c, "cells": tbl_cells},
                }
            )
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
        if (u_bb[3] - u_bb[1]) > policy.max_line_height_ratio * u_h or (
            table_boxes and _inside_any_table(bb, table_boxes, policy)
        ):
            continue
        raw_items.append((txt, u_bb))
        upright_map[(u_bb[0], u_bb[1], u_bb[2], u_bb[3])] = bb
    heights = sorted(max(1.0, u_bb[3] - u_bb[1]) for _, u_bb in raw_items)
    h_med = heights[len(heights) // 2] if heights else 10000.0
    blocks: list[dict[str, Any]] = []
    for b_idx, line_items in enumerate(_group_ocr_lines(raw_items, w_mpt=u_w), 1):
        merged_text = _join_block_lines(line_items)
        u_bb = union_bbox([u for _, u in line_items], [0.0, 0.0, u_w, u_h])
        bb = union_bbox(
            [upright_map.get((u[0], u[1], u[2], u[3]), u) for _, u in line_items],
            [0.0, 0.0, ctx.w_mpt, ctx.h_mpt],
        )
        role = _assign_block_role(u_bb, merged_text, w_mpt=u_w, h_mpt=u_h, h_med=h_med)
        vstate, _ = classify_cell_decimal(merged_text)
        crit = "context" if role == "footnote" else ("critical" if _has_numeric_value(merged_text) else "normal")
        blocks.append(
            {
                "block_id": f"p{ctx.page_no}:ocr{b_idx}",
                "role": role,
                "bbox": bb,
                "pdf_mpt": bb,
                "text": merged_text,
                "visibility": "visible",
                "criticality": crit,
                "value_state": vstate,
                "address_ref": f"page:{ctx.page_no}:ocr:{b_idx}",
            }
        )
    return blocks


def _assemble_native_and_seals(
    ctx: _RegionContext, *, has_ocr_output: bool, block_offset: int, policy: AssemblyPolicy
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not (ctx.suspicious_native and has_ocr_output):
        for r in ctx.native_visible:
            ntext = str(r.get("text") or "")
            out.append(
                {
                    "block_id": f"p{ctx.page_no}:native{r.get('number', block_offset + len(out) + 1)}",
                    "role": "paragraph",
                    "bbox": [0.0, 0.0, ctx.w_mpt, ctx.h_mpt],
                    "text": ntext,
                    "visibility": "visible",
                    "criticality": "normal",
                    "value_state": "present" if ntext.strip() else "empty",
                    "address_ref": f"page:{ctx.page_no}:native:{r.get('number', 0)}",
                }
            )
    for r in ctx.native_hidden:
        htext = str(r.get("text") or "")
        out.append(
            {
                "block_id": f"p{ctx.page_no}:hidden{r.get('number', block_offset + len(out) + 1)}",
                "role": "paragraph",
                "bbox": [0.0, 0.0, ctx.w_mpt, ctx.h_mpt],
                "text": htext,
                "visibility": "hidden",
                "criticality": "normal",
                "value_state": "present" if htext.strip() else "empty",
                "address_ref": f"page:{ctx.page_no}:hidden:{r.get('number', 0)}",
            }
        )
    page_area = max(1.0, ctx.w_mpt * ctx.h_mpt)
    s_idx = 0
    for r in ctx.seals:
        bb = ctx.project(r.get("pdf_mpt"))
        if (
            ctx.crop is not None
            and max(0.0, (bb[2] - bb[0]) * (bb[3] - bb[1])) < page_area * policy.min_seal_area_ratio
        ):
            continue
        s_idx += 1
        out.append(
            {
                "block_id": f"p{ctx.page_no}:seal{s_idx}",
                "role": "stamp",
                "bbox": bb,
                "pdf_mpt": bb,
                "text": f"seal:{r.get('chromatic_ratio', 0)}",
                "visibility": "visible",
                "criticality": "context",
                "value_state": "present",
                "address_ref": f"page:{ctx.page_no}:seal:{s_idx}",
            }
        )
    return out


def _assemble_gaps(
    ctx: _RegionContext, table_boxes: Sequence[Sequence[float]], *, has_ocr_output: bool
) -> list[dict[str, Any]]:
    fallback = [0.0, 0.0, min(ctx.w_mpt, 100000.0), min(ctx.h_mpt, 20000.0)]
    table_union = union_bbox(table_boxes, fallback) if table_boxes else fallback
    out: list[dict[str, Any]] = []
    for gap in ctx.gaps:
        if gap == "suspicious_text_layer" and has_ocr_output:
            continue
        idx = len(out) + 1
        out.append(
            {
                "block_id": f"p{ctx.page_no}:gap{idx}",
                "role": "unreadable",
                "bbox": list(table_union) if gap == "degraded_grid" else list(fallback),
                "text": f"gap:{gap}",
                "visibility": "visible",
                "criticality": "normal",
                "value_state": "gap",
                "address_ref": f"page:{ctx.page_no}:gap:{idx}",
            }
        )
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
    blocks.extend(
        _assemble_native_and_seals(ctx, has_ocr_output=has_ocr_output, block_offset=len(blocks), policy=policy)
    )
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
    "compute_page_device_matrix",
    "extract_cell_reading",
    "pdf_mpt_poly_to_visual_bbox",
    "poly_bbox_mpt",
    "to_upright_bbox",
    "union_bbox",
]
