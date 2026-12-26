"""Table detection, cell ink gating, record sizing, and bounded cell retry helpers for local OCR."""

from __future__ import annotations

import copy
import math

from adapters.ocr.cascade import retry
from adapters.ocr.geometry.color import run_branch_a, run_branch_b
from adapters.ocr.geometry.dag import Affine2D
from adapters.ocr.geometry.remap import fused_remap_single_pass
from adapters.ocr.layout import grid, ruled
from adapters.ocr.layout.geometry import bounds, corners, decimals, device, turn
from adapters.ocr.layout.page import chain, clockwise, inverse, pt, worker

MAX_RESPONSE_BYTES = 32 << 20
MAX_PAGE_ROWS = 65_536
MAX_RECORD_BYTES = 262_144
MAX_TABLE_CELLS = 50_000


def points(poly):
    from adapters.ocr.layout.tiling import to_pdf_mpt

    worker.require(
        3 <= len(poly) <= 64 and all(math.isfinite(x) for p in poly for x in p),
        "coordinate",
    )
    return [[to_pdf_mpt(x) for x in p] for p in poly]


def fits(rows):
    return (
        len(rows) <= MAX_PAGE_ROWS
        and all(len(worker.encode(row)) <= MAX_RECORD_BYTES for row in rows)
        and len(worker.encode(rows)) < MAX_RESPONSE_BYTES - 32768
    )


def _interior_ink_pixels(fixed, cell, xs, ys):
    cl, ct, cr, cb = (int(v) for v in cell["box"])
    ins = max(4, min(8, int(min(cr - cl, cb - ct) * 0.12)))
    if cr - cl <= 2 * ins or cb - ct <= 2 * ins:
        return None
    x0, y0, x1, y1 = cl + ins, ct + ins, cr - ins, cb - ins
    cw, ch = x1 - x0, y1 - y0
    r0, r1 = cell["rows"]
    c0, c1 = cell["columns"]
    skip_y = {y - y0 for ry in ys[r0 + 1 : r1] for y in range(int(ry) - 2, int(ry) + 3) if y0 <= y < y1}
    skip_x = {x - x0 for cx in xs[c0 + 1 : c1] for x in range(int(cx) - 2, int(cx) + 3) if x0 <= x < x1}
    raw = fixed.crop((x0, y0, x1, y1)).convert("L").tobytes()
    row_dark = [sum(1 for x in range(cw) if raw[y * cw + x] < 160) for y in range(ch)]
    col_dark = [sum(1 for y in range(ch) if raw[y * cw + x] < 160) for x in range(cw)]
    if cw >= 28:
        skip_y.update(y for y, d in enumerate(row_dark) if d >= cw * 0.75)
    if ch >= 28:
        skip_x.update(x for x, d in enumerate(col_dark) if d >= ch * 0.75)
    return sum(
        1 for y in range(ch) if y not in skip_y
        for x in range(cw) if x not in skip_x and raw[y * cw + x] < 160
    )


def table(path, n, primary, readings, rows, *, rectified_img=None, eslav_engine=None, operators=None):
    dpi = primary["dpi"]
    q_cw = primary["correction_cw"] or 0
    if rectified_img is not None:
        fixed = rectified_img
        angle = float(primary.get("skew_deg") or 0.0)
        back = primary["inverse"]
    else:
        raw_rgb = worker.rasterize(path, n, dpi)
        branch_a = run_branch_a(raw_rgb)
        branch_b = run_branch_b(raw_rgb, branch_a)
        angle = grid.skew(branch_b.ocr_gray)
        deskew_m = turn(-angle, raw_rgb.size, raw_rgb.size) if angle else (1, 0, 0, 1, 0, 0)
        quad_m = clockwise(raw_rgb.size, q_cw)
        w, h = raw_rgb.size
        out_size = (h, w) if q_cw in (90, 270) else (w, h)
        fused_m = chain(deskew_m, quad_m)
        fixed = (
            fused_remap_single_pass(branch_b.ocr_gray, Affine2D(fused_m), out_size, fill=255)
            if (q_cw or angle)
            else branch_b.ocr_gray
        )
        if primary.get("geometry") is not None:
            _, matrix = device(primary["geometry"], dpi)
            back = inverse(chain(matrix, fused_m))
        else:
            back = primary["inverse"]
    forward = inverse(back)
    layout_words = readings.get("prepared") or [item for words in readings.values() for item in words]
    raw_hits = [
        (row, bounds([pt(forward, p) for p in w["pdf_pt"]]), w["text"])
        for row, w in layout_words
        if w["text"].strip()
    ]
    from adapters.ocr.layout.table_pipeline import TableRecognitionPipeline

    tables = TableRecognitionPipeline().detect_multi(fixed, tokens=raw_hits, operators=operators, dpi=dpi)
    if not tables:
        return []
    out_all = []
    total_cells = 0
    page_retry_budget = 280
    page_retries_used = 0
    clean_cache = {}
    for xs, ys, cells, diag in tables:
        if diag.get("degraded_grid") and "degraded_grid" not in rows[0]["gaps"]:
            rows[0]["gaps"].append("degraded_grid")
        total_cells += len(cells)
        worker.require(total_cells <= MAX_TABLE_CELLS, "table limit")
        for mode, words in readings.items():
            hits = [
                (row, bounds([pt(forward, p) for p in w["pdf_pt"]]), w["text"])
                for row, w in words
                if w["text"].strip()
            ]
            ruled.assign(cells, hits, mode)
        for cell in cells:
            cell["kind"] = "cell"
            dark = _interior_ink_pixels(fixed, cell, xs, ys)
            if dark is not None and dark < 16:
                cell["readings"].clear()
                cell["value_state"] = "empty"
            cell["pdf_mpt"] = points([pt(back, p) for p in corners(cell["box"])])
            ruled.compare(cell)

        def layout(group, _xs=xs, _ys=ys, _solver=diag.get("solver")):
            return [
                dict(
                    kind="table",
                    x=_xs,
                    y=_ys,
                    inverse=decimals(back),
                    deskew_ccw=str(angle),
                    solver=_solver,
                    **ruled.structure(group, len(_xs) - 1),
                    products=ruled.products(group),
                ),
                *group,
            ]

        initial = layout(cells)
        tbl_budget = min(220, max(0, page_retry_budget - page_retries_used))
        if tbl_budget > 0:
            try:
                from adapters.ocr.verification.cell_clean import clean_cell_once, is_single_text_line

                extra = []
                revised = copy.deepcopy(cells)
                targets = retry.disputed(fixed, revised, tbl_budget, clean_cache=clean_cache)
                page_retries_used += len(targets)
                for i in targets:
                    cell = revised[i]
                    cell["attempts"] = {}
                    cl, ct, cr, cb = (int(v) for v in cell["box"])
                    single_line = False
                    if cr - cl >= 8 and cb - ct >= 8:
                        cached_probe = clean_cell_once(fixed, (cl, ct, cr, cb), cache=clean_cache)
                        single_line = cached_probe.crop is not None and is_single_text_line(cached_probe.crop)
                    mode_order = ("cell_line", "cell_block") if single_line else ("cell_block", "cell_line")
                    for m_idx, mode in enumerate(mode_order):
                        words = []
                        meta = retry.local(
                            fixed,
                            cell,
                            back,
                            None,
                            mode,
                            words,
                            dpi=dpi,
                            offset=len(rows) + len(out_all) + len(extra) + 1,
                            eslav_engine=eslav_engine,
                            clean_cache=clean_cache,
                        )
                        meta["crop_to_deskew"] = decimals(meta["crop_to_deskew"])
                        cell["attempts"][mode] = meta
                        for word in words:
                            extra.append(
                                dict(
                                    kind="word",
                                    profile=mode,
                                    px=word["quad"],
                                    text=word["text"],
                                    pdf_mpt=points(word["pdf_pt"]),
                                    confidence=str(word["confidence"]),
                                )
                            )
                        if m_idx == 0 and meta.get("status") == "read":
                            break
                    ruled.compare(cell)
                proposed = extra + layout(revised)
                if fits(rows + out_all + proposed):
                    out_all.extend(proposed)
                    continue
                rows[0]["gaps"].append("retry_limit")
            except Exception:
                rows[0]["gaps"].append("retry_unavailable")
        out_all.extend(initial)
    return out_all
