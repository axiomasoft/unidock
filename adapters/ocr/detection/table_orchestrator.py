"""Plugin-based multi-channel table detection orchestrator (`tsr-grid/1`)."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from PIL import Image

from adapters.ocr.contracts.evidence import EvidenceBundle
from adapters.ocr.detection.borderless import detect_borderless_grid
from adapters.ocr.detection.channels.cv_lines import CV_MAX_COLS, CV_MAX_ROWS
from adapters.ocr.detection.channels.registry import (
    BorderlessWhitespaceDetector,
    ChannelDetectionInput,
    ChannelDetector,
    ChannelDetectorRegistry,
    ChannelEvidence,
    CvMorphLineDetector,
    NeuralTsrDetector,
    VectorChannelDetector,
    default_channel_registry,
)
from adapters.ocr.detection.channels.vector_channel import vector_prob_grid
from adapters.ocr.detection.config import CvLinePolicy, QualityGatePolicy
from adapters.ocr.detection.filters import (
    GridFilterPipeline,
    is_outer_drawing_frame,
    passes_borderless_row_density,
    passes_table_quality_gate,
    ruled_component_tables,
)
from adapters.ocr.detection.ink_assign import Token, assign_tokens_ink_aware
from adapters.ocr.detection.milp.milp_tiling import (
    FusionWeights,
    fuse_axes,
    score_grid_edges,
    solve_rectangular_tiling,
)
from adapters.ocr.detection.tsr_tatr import (
    ArchetypeConfig,
    TsrOnnxRuntime,
    classify_archetype,
    split_merged_tables,
)
from adapters.ocr.geometry.tiling import to_pdf_mpt
from adapters.ocr.verification.grid_verifier import build_cell_address, verify_tsr_grid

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
    tok_objs = [t if hasattr(t, "box") else Token(token_id=t[0], box=tuple(float(v) for v in t[1]), text=t[2]) for t in tokens]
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
        h_s, v_s = score_grid_edges([float(x) for x in xs], [float(y) for y in ys], ws_h_probs=bl.h_probs, ws_v_probs=bl.v_probs, tokens=band)
        tiling = solve_rectangular_tiling(h_s, v_s)
        if len(tiling.rectangles) <= 1:
            continue
        populated_cols = {c0 for _r0, _r1, c0, _c1 in tiling.rectangles if any(xs[c0] <= 0.5 * (t.box[0] + t.box[2]) < xs[c0 + 1] for t in band)}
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
        cells = [dict(rows=[r0, r1], columns=[c0, c1], readings={}, box=[xs[c0], ys[r0], xs[c1], ys[r1]]) for r0, r1, c0, c1 in tiling.rectangles]
        cand = (xs, ys, cells, dict(vertical=bl.v_probs, horizontal=bl.h_probs, recovered=[], solver=f"borderless_{tiling.backend}", degraded_grid=tiling.degraded_grid, branch_b={}))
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


def recognize_table_grid(
    *,
    page: int = 1,
    table_id: str = "t0",
    image: Image.Image | None = None,
    tokens: Sequence[Token] = (),
    operators: dict[str, Any] | None = None,
    dpi: int = 300,
    table_box: Sequence[float] | None = None,
    page_size_px: Sequence[float] | None = None,
    curved: bool = False,
    tsr_runtime: TsrOnnxRuntime | None = None,
    tsr_runner: Callable[..., dict[str, Any]] | None = None,
    fusion_weights: FusionWeights = FusionWeights(),
    archetype_config: ArchetypeConfig = ArchetypeConfig(),
    highspy_module: Any | None = None,
    force_milp_timeout: bool = False,
    address_base: dict[str, Any] | None = None,
    table_path: Sequence[str] | None = None,
    nested_depth: int = 0,
    nested_extractor: Callable[[dict[str, Any], Sequence[Token], int], list[dict[str, Any]]] | None = None,
    pdf_to_px: Callable[[float, float], tuple[float, float]] | None = None,
    crop_box: Sequence[float] | None = None,
    explicit_x_axes: Sequence[float] = (),
    explicit_y_axes: Sequence[float] = (),
    channel_registry: ChannelDetectorRegistry | None = None,
) -> tuple[dict[str, Any], list[EvidenceBundle]]:
    """Run the pluggable multi-channel hybrid TSR pipeline and return a verified `tsr-grid/1` document."""
    if nested_depth > MAX_NESTED_DEPTH:
        raise ValueError(f"nested_depth_exceeded:{nested_depth}")
    reg = channel_registry or default_channel_registry()
    gaps: list[str] = []
    bundles: list[EvidenceBundle] = []
    path_seq = list(table_path) if table_path else [table_id]
    pw, ph = _resolve_page_bounds(image, page_size_px, tokens)
    box = tuple(float(v) for v in table_box) if table_box is not None else (0.0, 0.0, pw, ph)
    base_inp = ChannelDetectionInput(
        image=image, tokens=tokens, operators=operators, dpi=dpi, table_box=box,
        curved=curved, pdf_to_px=pdf_to_px, crop_box=crop_box, tsr_runtime=tsr_runtime, tsr_runner=tsr_runner,
    )
    ev_vec = reg.get("vector").detect(base_inp)
    ev_cv = reg.get("cv_lsd").detect(base_inp)
    y_seed = ev_vec.y_axes or ev_cv.y_axes
    ev_tsr = reg.get("tsr_onnx").detect(
        ChannelDetectionInput(**{**base_inp.__dict__, "row_bounds": tuple((a, b) for a, b in zip(y_seed, y_seed[1:]))})
    )
    if ev_tsr.gap:
        gaps.append(ev_tsr.gap)
    vec_obs = ev_vec.status == "ok"
    ev_bl = (
        reg.get("borderless").detect(base_inp)
        if (not vec_obs and len(ev_cv.x_axes) < 2)
        else ChannelEvidence("borderless", "skipped", meta={"rivers_count": 0, "passed_alignment_test": False})
    )

    n_rows_est = max(1, len(ev_vec.y_axes or ev_cv.y_axes or ev_tsr.y_axes or ev_bl.y_axes) - 1)
    x_axes = fuse_axes([*ev_vec.x_axes, *explicit_x_axes], ev_cv.x_axes, ev_tsr.x_axes, ev_bl.x_axes, axis_kind="x", tokens=tokens, dpi=dpi, n_rows=n_rows_est)
    y_axes = fuse_axes([*ev_vec.y_axes, *explicit_y_axes], ev_cv.y_axes, ev_tsr.y_axes, ev_bl.y_axes, axis_kind="y", tokens=tokens, dpi=dpi, n_rows=n_rows_est)
    x_axes = x_axes if len(x_axes) >= 2 else [box[0], max(box[0] + 20.0, box[2])]
    y_axes = y_axes if len(y_axes) >= 2 else [box[1], max(box[1] + 20.0, box[3])]

    vec_h, vec_v = vector_prob_grid(ev_vec.segments, x_axes, y_axes) if vec_obs else (None, None)
    h_s, v_s = score_grid_edges(
        x_axes, y_axes, vec_h_probs=vec_h, vec_v_probs=vec_v, vec_observed=vec_obs,
        cv_h_probs=ev_cv.h_probs, cv_v_probs=ev_cv.v_probs, tsr_h_probs=ev_tsr.h_probs, tsr_v_probs=ev_tsr.v_probs,
        ws_h_probs=ev_bl.h_probs, ws_v_probs=ev_bl.v_probs, tokens=tokens, weights=fusion_weights,
    )
    tiling = solve_rectangular_tiling(h_s, v_s, gamma_cont=fusion_weights.gamma_cont, highspy_module=highspy_module, force_timeout=force_milp_timeout)
    if tiling.degraded_grid:
        gaps.append("degraded_grid")

    px_to_pt = 72.0 / max(dpi, 1)
    x_mpt, y_mpt = [to_pdf_mpt(x * px_to_pt) for x in x_axes], [to_pdf_mpt(y * px_to_pt) for y in y_axes]
    raw_cells = _build_grid_cells(tiling, x_axes, y_axes, x_mpt, y_mpt, table_id=table_id, path_seq=path_seq, address_base=address_base)
    ares = assign_tokens_ink_aware(raw_cells, tokens, h_wall_strength=tiling.h_edges, v_wall_strength=tiling.v_edges, x_axes=x_axes, y_axes=y_axes, page_image=image, dpi=dpi, address_base=address_base)
    bundles.extend(ares.evidence_bundles)
    cells_out = _materialize_cells_with_nesting(raw_cells, ares, nested_extractor=nested_extractor, nested_depth=nested_depth, gaps=gaps)

    n_rows_f, n_cols_f = len(y_axes) - 1, len(x_axes) - 1
    archetype = classify_archetype(
        (x_axes[0], y_axes[0], x_axes[-1], y_axes[-1]), (pw, ph), dpi=dpi, rows=n_rows_f, cols=n_cols_f,
        token_density=len(tokens) / max(1, n_rows_f * n_cols_f), has_border=vec_obs or ev_cv.status == "ok",
        is_bottom_zone=y_axes[0] >= 0.75 * ph, config=archetype_config,
    )
    doc = _assemble_tsr_grid_doc(
        page=page, table_id=table_id, archetype=archetype, dpi=dpi, x_axes=x_axes, y_axes=y_axes,
        x_mpt=x_mpt, y_mpt=y_mpt, ev_vec=ev_vec, ev_cv=ev_cv, ev_tsr=ev_tsr, ev_bl=ev_bl,
        tiling=tiling, nested_depth=nested_depth, cells_out=cells_out, ares=ares, gaps=gaps,
    )
    rep = verify_tsr_grid(doc, input_token_ids=[sid for t in tokens for sid in t.all_ids()], token_boxes=[t.box for t in tokens], table_image=image, dpi=dpi, address_base=address_base)
    bundles.extend(rep.evidence_bundles)
    return doc, bundles


def recognize_page_tables(
    page_box: Sequence[float],
    segments: Sequence[Any],
    tokens: Sequence[Token],
    *,
    page: int = 1,
    dpi: int = 300,
    gap_factor: float = 2.0,
    **kwargs: Any,
):
    """Split a page into distinct table regions via XY-Cut++ and recognize each as `tsr-grid/1`."""
    out = []
    for idx, rbox in enumerate(split_merged_tables(page_box, segments, tokens, gap_factor=gap_factor)):
        rtoks = [t for t in tokens if t.box[2] > rbox[0] and t.box[0] < rbox[2] and t.box[3] > rbox[1] and t.box[1] < rbox[3]]
        out.append(recognize_table_grid(page=page, table_id=f"p{page}-t{idx}", table_box=rbox, page_size_px=page_box[2:], tokens=rtoks, dpi=dpi, **kwargs))
    return out


@dataclass(frozen=True)
class TableDetectionOrchestrator:
    """Single entry point unifying pluggable Channels A/B/C, borderless, GridFilterPipeline, and verify_tsr_grid."""

    cv_policy: CvLinePolicy = CvLinePolicy()
    filter_pipeline: GridFilterPipeline = GridFilterPipeline()
    fusion_weights: FusionWeights = FusionWeights()
    channel_registry: ChannelDetectorRegistry = field(default_factory=default_channel_registry)

    @classmethod
    def from_model_bundle(
        cls,
        model_bundle: Any,
        *,
        cv_policy: CvLinePolicy = CvLinePolicy(),
        filter_pipeline: GridFilterPipeline = GridFilterPipeline(),
        channel_registry: ChannelDetectorRegistry | None = None,
    ) -> "TableDetectionOrchestrator":
        """Build an orchestrator using verified `tsr_edge_model` weights when present in `model_bundle`."""
        tsr_model = getattr(model_bundle, "tsr_edge_model", None) if model_bundle is not None else None
        fw = FusionWeights.from_tsr_edge_model(tsr_model) if tsr_model is not None else FusionWeights()
        return cls(
            cv_policy=cv_policy,
            filter_pipeline=filter_pipeline,
            fusion_weights=fw,
            channel_registry=channel_registry or default_channel_registry(),
        )

    def detect_multi(
        self,
        image: Image.Image,
        *,
        tokens: Sequence[Any] = (),
        operators: dict[str, Any] | None = None,
        dpi: int = 300,
        pdf_to_px: Callable[[float, float], tuple[float, float]] | None = None,
        crop_box: Sequence[float] | None = None,
    ) -> list[tuple[Any, ...]]:
        """Detect one or more verified tables on a rectified page image."""
        inp = ChannelDetectionInput(
            image=image, tokens=tokens, operators=operators, dpi=dpi,
            table_box=(0.0, 0.0, float(image.width), float(image.height)),
            pdf_to_px=pdf_to_px, crop_box=crop_box, cv_policy=self.cv_policy,
        )
        ev_vec = self.channel_registry.get("vector").detect(inp)
        ev_full = self.channel_registry.get("cv_lsd").detect(inp).meta["cv_evidence"]
        comp_tables = ruled_component_tables(ev_full, image.width, image.height, tokens, pipeline=self.filter_pipeline)
        if comp_tables:
            return comp_tables

        xs, ys = [round(x) for x in ev_full.x_axes], [round(y) for y in ev_full.y_axes]
        no_ruled = not (2 <= len(xs) <= CV_MAX_COLS and 2 <= len(ys) <= CV_MAX_ROWS)
        is_frame = (not no_ruled) and is_outer_drawing_frame(xs, ys, image.width, image.height)
        if no_ruled or is_frame:
            if ev_vec.status == "ok" and len(ev_vec.x_axes) >= 2 and len(ev_vec.y_axes) >= 2:
                axs, ays = [round(x) for x in ev_vec.x_axes], [round(y) for y in ev_vec.y_axes]
                vh, vv = vector_prob_grid(ev_vec.segments, axs, ays)
                hs, vs = score_grid_edges([float(x) for x in axs], [float(y) for y in ays], vec_h_probs=vh, vec_v_probs=vv, vec_observed=True, tokens=tokens, weights=self.fusion_weights)
                tiling = solve_rectangular_tiling(hs, vs, gamma_cont=self.fusion_weights.gamma_cont)
                if passes_table_quality_gate(tiling.rectangles, axs, ays, tokens, v_probs=vv, policy=self.filter_pipeline.quality_policy):
                    cells = [dict(rows=[r0, r1], columns=[c0, c1], readings={}, box=[axs[c0], ays[r0], axs[c1], ays[r1]]) for r0, r1, c0, c1 in tiling.rectangles]
                    return [(axs, ays, cells, dict(vertical=vv, horizontal=vh, recovered=[], solver=f"vec_{tiling.backend}", degraded_grid=tiling.degraded_grid, branch_b=ev_full.branch_b_summary))]
            from adapters.ocr.detection.horizontal_ruled import detect_horizontal_ruled_table

            hr_tables = detect_horizontal_ruled_table(ev_full, tokens, image.width, image.height, quality_policy=self.filter_pipeline.quality_policy)
            if hr_tables:
                return hr_tables
            b_xs, b_ys, b_cells, b_diag = detect_borderless_band(
                tokens,
                (0.0, 0.0, float(image.width), float(image.height)),
                quality_policy=self.filter_pipeline.quality_policy,
            )
            return [(b_xs, b_ys, b_cells, b_diag)] if b_cells else []

        h_s, v_s = score_grid_edges([float(x) for x in xs], [float(y) for y in ys], cv_h_probs=ev_full.h_probs, cv_v_probs=ev_full.v_probs, tokens=tokens, weights=self.fusion_weights)
        tiling = solve_rectangular_tiling(h_s, v_s, gamma_cont=self.fusion_weights.gamma_cont)
        if not passes_table_quality_gate(tiling.rectangles, xs, ys, tokens, v_probs=ev_full.v_probs, policy=self.filter_pipeline.quality_policy):
            return []
        cells = [dict(rows=[r0, r1], columns=[c0, c1], readings={}, box=[xs[c0], ys[r0], xs[c1], ys[r1]]) for r0, r1, c0, c1 in tiling.rectangles]
        return [(xs, ys, cells, dict(vertical=ev_full.v_probs, horizontal=ev_full.h_probs, recovered=[], solver=tiling.backend, degraded_grid=tiling.degraded_grid, branch_b=ev_full.branch_b_summary))]

    def recognize(self, **kwargs: Any) -> tuple[dict[str, Any], list[EvidenceBundle]]:
        """Delegate full `tsr-grid/1` recognition with Channel C and `verify_tsr_grid`."""
        kwargs.setdefault("channel_registry", self.channel_registry)
        return recognize_table_grid(**kwargs)


TableRecognitionPipeline = TableDetectionOrchestrator

__all__ = [
    "MAX_NESTED_DEPTH",
    "BorderlessWhitespaceDetector",
    "ChannelDetectionInput",
    "ChannelDetector",
    "ChannelDetectorRegistry",
    "ChannelEvidence",
    "CvMorphLineDetector",
    "NeuralTsrDetector",
    "TableDetectionOrchestrator",
    "TableRecognitionPipeline",
    "VectorChannelDetector",
    "default_channel_registry",
    "detect_borderless_band",
    "recognize_page_tables",
    "recognize_table_grid",
]
