"""Borderless band detection and `tsr-grid/1` cell/document builders."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from PIL import Image

from adapters.ocr.detection.borderless import detect_borderless_grid
from adapters.ocr.detection.channels.registry import ChannelEvidence
from adapters.ocr.detection.config import QualityGatePolicy
from adapters.ocr.detection.filters import passes_borderless_row_density, passes_table_quality_gate
from adapters.ocr.detection.ink_assign import Token
from adapters.ocr.detection.milp.milp_tiling import score_grid_edges, solve_rectangular_tiling
from adapters.ocr.verification.grid_verifier import build_cell_address

MAX_NESTED_DEPTH = 3


def detect_borderless_band(
    tokens: Sequence[Any],
    region_box: tuple[float, float, float, float],
    *,
    quality_policy: QualityGatePolicy | None = None,
):
    """Detect borderless tables on tightly bounded vertical token bands (never full page)."""
    del region_box
    if len(tokens) < 6:
        return [], [], [], {}
    tok_objs = [
        t
        if hasattr(t, "box")
        else Token(token_id=t[0], box=(float(t[1][0]), float(t[1][1]), float(t[1][2]), float(t[1][3])), text=t[2])
        for t in tokens
    ]
    heights = sorted(max(1.0, t.box[3] - t.box[1]) for t in tok_objs)
    h_med = heights[len(heights) // 2]
    ordered = sorted(tok_objs, key=lambda t: (t.box[1], t.box[0]))
    bands: list[list[Token]] = [[ordered[0]]]
    band_max_y = ordered[0].box[3]
    for tok in ordered[1:]:
        if tok.box[1] - band_max_y > max(2.8 * h_med, 24.0):
            bands.append([tok])
            band_max_y = tok.box[3]
        else:
            bands[-1].append(tok)
            band_max_y = max(band_max_y, tok.box[3])
    best = None
    for band in bands:
        if len(band) < 6:
            continue
        b_box = (
            min(t.box[0] for t in band) - 4.0,
            min(t.box[1] for t in band) - 4.0,
            max(t.box[2] for t in band) + 4.0,
            max(t.box[3] for t in band) + 4.0,
        )
        bl = detect_borderless_grid(band, b_box)
        if bl.status != "ok" or not bl.passed_alignment_test or len(bl.x_axes) < 3 or len(bl.y_axes) < 3:
            continue
        xs, ys = [round(x) for x in bl.x_axes], [round(y) for y in bl.y_axes]
        h_s, v_s = score_grid_edges(
            [float(x) for x in xs], [float(y) for y in ys], ws_h_probs=bl.h_probs, ws_v_probs=bl.v_probs, tokens=band
        )
        tiling = solve_rectangular_tiling(h_s, v_s)
        if len(tiling.rectangles) <= 1:
            continue
        populated_cols = {
            c0
            for _r0, _r1, c0, _c1 in tiling.rectangles
            if any(xs[c0] <= 0.5 * (t.box[0] + t.box[2]) < xs[c0 + 1] for t in band)
        }
        if len(populated_cols) < 2:
            continue
        q_pol = quality_policy or QualityGatePolicy()
        if not passes_table_quality_gate(
            tiling.rectangles,
            xs,
            ys,
            band,
            v_probs=bl.v_probs,
            policy=q_pol,
        ):
            continue
        if not passes_borderless_row_density(tiling.rectangles, xs, ys, band, q_pol):
            continue
        cells = [
            dict(rows=[r0, r1], columns=[c0, c1], readings={}, box=[xs[c0], ys[r0], xs[c1], ys[r1]])
            for r0, r1, c0, c1 in tiling.rectangles
        ]
        cand = (
            xs,
            ys,
            cells,
            dict(
                vertical=bl.v_probs,
                horizontal=bl.h_probs,
                recovered=[],
                solver=f"borderless_{tiling.backend}",
                degraded_grid=tiling.degraded_grid,
                branch_b={},
            ),
        )
        if best is None or len(cells) > len(best[2]):
            best = cand
    return best if best is not None else ([], [], [], {})


def _build_grid_cells(
    tiling,
    x_axes: Sequence[float],
    y_axes: Sequence[float],
    x_mpt: Sequence[int],
    y_mpt: Sequence[int],
    *,
    table_id: str,
    path_seq: Sequence[str],
    address_base: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    return [
        {
            "cell_id": f"{table_id}-r{r0}c{c0}",
            "rows": [r0, r1],
            "columns": [c0, c1],
            "rowspan": r1 - r0,
            "colspan": c1 - c0,
            "box_px": [x_axes[c0], y_axes[r0], x_axes[c1], y_axes[r1]],
            "pdf_mpt": [
                [x_mpt[c0], y_mpt[r0]],
                [x_mpt[c1], y_mpt[r0]],
                [x_mpt[c1], y_mpt[r1]],
                [x_mpt[c0], y_mpt[r1]],
            ],
            "address": build_cell_address(address_base, table_path=path_seq, row=r0, col=c0),
        }
        for r0, r1, c0, c1 in tiling.rectangles
    ]


def _materialize_cells_with_nesting(
    raw_cells: Sequence[dict[str, Any]],
    ares: Any,
    *,
    nested_extractor: Callable[[dict[str, Any], Sequence[Token], int], list[dict[str, Any]]] | None,
    nested_depth: int,
    gaps: list[str],
) -> list[dict[str, Any]]:
    cells_out: list[dict[str, Any]] = []
    for idx, rc in enumerate(raw_cells):
        state, text, dec = ares.cell_states[idx]
        ctoks = ares.cell_tokens[idx]
        cdoc: dict[str, Any] = {
            **rc,
            "state": state,
            "text": text,
            "decimal_value": dec,
            "token_ids": [sid for t in ctoks for sid in t.all_ids()],
            "gap_code": "cell_gap" if state == "gap" else None,
            "evidence_bundle_id": None,
        }
        if nested_extractor is not None:
            probe = nested_extractor(cdoc, ctoks, nested_depth + 1)
            if probe:
                if nested_depth >= MAX_NESTED_DEPTH:
                    gaps.append("nested_depth_exceeded")
                    cdoc["state"], cdoc["gap_code"] = "gap", "nested_depth_exceeded"
                else:
                    cdoc["nested_tables"] = probe
        cells_out.append(cdoc)
    return cells_out


def _resolve_page_bounds(
    image: Image.Image | None,
    page_size_px: Sequence[float] | None,
    tokens: Sequence[Token],
) -> tuple[float, float]:
    if image is not None:
        return float(image.width), float(image.height)
    if page_size_px is not None:
        return float(page_size_px[0]), float(page_size_px[1])
    return (
        max((t.box[2] for t in tokens), default=100.0) + 10.0,
        max((t.box[3] for t in tokens), default=100.0) + 10.0,
    )


def _assemble_tsr_grid_doc(
    *,
    page: int,
    table_id: str,
    archetype: str,
    dpi: int,
    x_axes: Sequence[float],
    y_axes: Sequence[float],
    x_mpt: Sequence[int],
    y_mpt: Sequence[int],
    ev_vec: ChannelEvidence,
    ev_cv: ChannelEvidence,
    ev_tsr: ChannelEvidence,
    ev_bl: ChannelEvidence,
    tiling: Any,
    nested_depth: int,
    cells_out: list[dict[str, Any]],
    ares: Any,
    gaps: Sequence[str],
) -> dict[str, Any]:
    return {
        "v": 1,
        "schema": "tsr-grid/1",
        "page": page,
        "table_id": table_id,
        "archetype": archetype,
        "dpi": dpi,
        "x_axes_px": [round(v, 3) for v in x_axes],
        "y_axes_px": [round(v, 3) for v in y_axes],
        "x_axes_mpt": list(x_mpt),
        "y_axes_mpt": list(y_mpt),
        "channels": {
            "vector": {"status": ev_vec.status, "segments_used": ev_vec.meta["segments_used"]},
            "cv_lsd": {
                "status": ev_cv.status,
                "segments_used": ev_cv.meta["segments_used"],
                "branch_b_stamp_suppressed": ev_cv.meta["branch_b_stamp_suppressed"],
            },
            "tsr_onnx": {
                "model_id": ev_tsr.meta["model_id"],
                "status": ev_tsr.status,
                "tiled_strips": ev_tsr.meta["tiled_strips"],
            },
            "borderless": {
                "status": ev_bl.status,
                "rivers_count": ev_bl.meta["rivers_count"],
                "passed_alignment_test": ev_bl.meta["passed_alignment_test"],
            },
        },
        "solver": {
            "backend": tiling.backend,
            "time_ms": round(tiling.time_ms, 3),
            "time_limit_s": tiling.time_limit_s,
            "threads": tiling.threads,
            "degraded_grid": tiling.degraded_grid,
            "objective": round(tiling.objective, 4),
        },
        "nested_depth": nested_depth,
        "cells": cells_out,
        "unassigned_gaps": [
            {
                "token_id": g.token_id,
                "text": g.text,
                "box_px": [round(v, 3) for v in g.box_px],
                "best_cost": g.best_cost,
                "runner_up_cost": g.runner_up_cost,
                "reason": g.reason,
                "evidence_bundle_id": g.evidence_bundle_id,
            }
            for g in ares.unassigned_gaps
        ],
        "invariants": {"passed": False, "uir": 0.0, "checks": {}, "violations": []},
        "gaps": sorted(set(gaps)),
    }
