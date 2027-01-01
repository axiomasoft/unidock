"""Table detection, cell ink gating, record sizing, and bounded cell retry helpers for local OCR."""

from __future__ import annotations

import copy
import math
import subprocess

from adapters.ocr.arbitration.reading_arbiter import reconcile_column_base_case
from adapters.ocr.arbitration.triggers import detect_numeric_columns
from adapters.ocr.cascade import retry
from adapters.ocr.detection import grid, ruled
from adapters.ocr.detection.table_orchestrator import TableDetectionOrchestrator
from adapters.ocr.engines import worker
from adapters.ocr.geometry.affine import bounds, chain, corners, decimals, device, inverse, pt, turn
from adapters.ocr.geometry.color import run_branch_a, run_branch_b
from adapters.ocr.geometry.dag import Affine2D
from adapters.ocr.geometry.page_orient import clockwise
from adapters.ocr.geometry.remap import fused_remap_single_pass
from adapters.ocr.geometry.tiling import to_pdf_mpt
from adapters.ocr.verification.cell_clean import clean_cell_once, is_single_text_line

MAX_RESPONSE_BYTES = 32 << 20
MAX_PAGE_ROWS = 65_536
MAX_RECORD_BYTES = 262_144
MAX_TABLE_CELLS = 50_000


def points(poly):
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
    return sum(1 for y in range(ch) if y not in skip_y for x in range(cw) if x not in skip_x and raw[y * cw + x] < 160)


def _resolve_table_raster(path, n, primary, rectified_img):
    dpi = primary["dpi"]
    q_cw = primary["correction_cw"] or 0
    if rectified_img is not None:
        return rectified_img, float(primary.get("skew_deg") or 0.0), primary["inverse"]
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
    return fixed, angle, back


def _format_table_layout(group, xs, ys, back, angle, solver):
    return [
        dict(
            kind="table",
            x=xs,
            y=ys,
            inverse=decimals(back),
            deskew_ccw=str(angle),
            solver=solver,
            **ruled.structure(group, len(xs) - 1),
            products=ruled.products(group),
        ),
        *group,
    ]


def _run_disputed_cell_retries(fixed, cells, back, dpi, base_offset, tbl_budget, *, eslav_engine, clean_cache):
    extra: list[dict[str, object]] = []
    revised = copy.deepcopy(cells)
    num_cols = detect_numeric_columns(revised)
    targets = retry.disputed(fixed, revised, tbl_budget, clean_cache=clean_cache)
    for i in targets:
        cell = revised[i]
        cell["attempts"] = {}
        cols = list(cell.get("columns") or ())
        is_num_col = len(cols) == 2 and int(cols[1]) - int(cols[0]) == 1 and int(cols[0]) in num_cols
        cl, ct, cr, cb = (int(v) for v in cell["box"])
        single_line = False
        if cr - cl >= 8 and cb - ct >= 8:
            cached_probe = clean_cell_once(fixed, (cl, ct, cr, cb), cache=clean_cache)
            single_line = cached_probe.crop is not None and is_single_text_line(cached_probe.crop)
        mode_order = ("cell_line", "cell_block") if single_line else ("cell_block", "cell_line")
        for m_idx, mode in enumerate(mode_order):
            words: list[dict[str, object]] = []
            meta = retry.local(
                fixed,
                cell,
                back,
                None,
                mode,
                words,
                dpi=dpi,
                offset=base_offset + len(extra) + 1,
                eslav_engine=eslav_engine,
                clean_cache=clean_cache,
                is_numeric_col=is_num_col,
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
    if reconcile_column_base_case(revised):
        for cell in revised:
            if (cell.get("attempts") or {}).get("cell_symbol", {}).get("kind") == "column_base_case_consensus":
                ruled.compare(cell)
    return extra, revised, len(targets)


def _resolve_table_orchestrator(
    *,
    model_bundle=None,
    registry_root=None,
    model_load_policy=None,
) -> TableDetectionOrchestrator:
    """Resolve TableDetectionOrchestrator with fail-closed optional ModelBundleLoader wiring."""
    if model_bundle is not None:
        return TableDetectionOrchestrator.from_model_bundle(model_bundle)
    if registry_root is not None:
        from adapters.ocr.engines.model_loader import ModelBundleLoader

        bundle = ModelBundleLoader(registry_root, policy=model_load_policy).load_bundle()
        return TableDetectionOrchestrator.from_model_bundle(bundle)
    return TableDetectionOrchestrator()


def table(
    path,
    n,
    primary,
    readings,
    rows,
    *,
    rectified_img=None,
    eslav_engine=None,
    operators=None,
    model_bundle=None,
    registry_root=None,
    model_load_policy=None,
):
    dpi = primary["dpi"]
    fixed, angle, back = _resolve_table_raster(path, n, primary, rectified_img)
    forward = inverse(back)
    layout_words = readings.get("prepared") or [item for words in readings.values() for item in words]
    raw_hits = [
        (row, bounds([pt(forward, p) for p in w["pdf_pt"]]), w["text"]) for row, w in layout_words if w["text"].strip()
    ]
    orchestrator = _resolve_table_orchestrator(
        model_bundle=model_bundle,
        registry_root=registry_root,
        model_load_policy=model_load_policy,
    )
    tables = orchestrator.detect_multi(fixed, tokens=raw_hits, operators=operators, dpi=dpi)
    if not tables:
        return []
    out_all: list[dict[str, object]] = []
    total_cells = page_retries_used = 0
    page_retry_budget = 280
    clean_cache: dict[tuple[int, tuple[int, int, int, int]], object] = {}
    for xs, ys, cells, diag in tables:
        if diag.get("degraded_grid") and "degraded_grid" not in rows[0]["gaps"]:
            rows[0]["gaps"].append("degraded_grid")
        total_cells += len(cells)
        worker.require(total_cells <= MAX_TABLE_CELLS, "table limit")
        for mode, words in readings.items():
            hits = [
                (row, bounds([pt(forward, p) for p in w["pdf_pt"]]), w["text"]) for row, w in words if w["text"].strip()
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

        tbl_budget = min(220, max(0, page_retry_budget - page_retries_used))
        if tbl_budget > 0:
            try:
                extra, revised, used = _run_disputed_cell_retries(
                    fixed,
                    cells,
                    back,
                    dpi,
                    len(rows) + len(out_all),
                    tbl_budget,
                    eslav_engine=eslav_engine,
                    clean_cache=clean_cache,
                )
                page_retries_used += used
                proposed = extra + _format_table_layout(revised, xs, ys, back, angle, diag.get("solver"))
                if fits(rows + out_all + proposed):
                    out_all.extend(proposed)
                    continue
                rows[0]["gaps"].append("retry_limit")
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                rows[0]["gaps"].append("retry_unavailable")
        if reconcile_column_base_case(cells):
            for cell in cells:
                if (cell.get("attempts") or {}).get("cell_symbol", {}).get("kind") == "column_base_case_consensus":
                    ruled.compare(cell)
        out_all.extend(_format_table_layout(cells, xs, ys, back, angle, diag.get("solver")))
    return out_all


__all__ = [
    "MAX_PAGE_ROWS",
    "MAX_RECORD_BYTES",
    "MAX_RESPONSE_BYTES",
    "MAX_TABLE_CELLS",
    "_interior_ink_pixels",
    "_resolve_table_orchestrator",
    "fits",
    "points",
    "table",
]
