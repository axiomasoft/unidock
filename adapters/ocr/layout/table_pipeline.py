"""Unified TableRecognitionPipeline composing Channels A/B/C, borderless, GridFilterPipeline, and verify_tsr_grid."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from PIL import Image

from adapters.ocr.contracts.evidence import EvidenceBundle
from adapters.ocr.detection.channels.cv_lines import (
    CV_MAX_COLS,
    CV_MAX_ROWS,
    extract_cv_lines,
    normalize_channel_a_segments,
)
from adapters.ocr.detection.config import CvLinePolicy
from adapters.ocr.detection.filters import (
    GridFilterPipeline,
    is_outer_drawing_frame,
    passes_table_quality_gate,
    ruled_component_tables,
)
from adapters.ocr.detection.milp.milp_tiling import (
    FusionWeights,
    score_grid_edges,
    solve_rectangular_tiling,
)


def _vec_prob_grid(segments: Sequence[Any], x_axes: Sequence[float], y_axes: Sequence[float]) -> tuple[list[list[float]], list[list[float]]]:
    n_rows, n_cols = len(y_axes) - 1, len(x_axes) - 1
    h_p = [[0.0] * n_cols for _ in range(n_rows + 1)]
    v_p = [[0.0] * (n_cols + 1) for _ in range(n_rows)]
    for s in segments:
        if s.orientation == "H":
            r = min(range(len(y_axes)), key=lambda i: abs(y_axes[i] - s.coord))
            for c in range(n_cols):
                if min(s.x1, x_axes[c + 1]) - max(s.x0, x_axes[c]) >= 0.45 * max(1.0, x_axes[c + 1] - x_axes[c]):
                    h_p[r][c] = max(h_p[r][c], s.prob)
        else:
            c = min(range(len(x_axes)), key=lambda i: abs(x_axes[i] - s.coord))
            for r in range(n_rows):
                if min(s.y1, y_axes[r + 1]) - max(s.y0, y_axes[r]) >= 0.45 * max(1.0, y_axes[r + 1] - y_axes[r]):
                    v_p[r][c] = max(v_p[r][c], s.prob)
    return h_p, v_p


@dataclass(frozen=True)
class TableRecognitionPipeline:
    """Single entry point unifying vector (A), CV (B), optional TSR ONNX (C), borderless, and filtering."""

    cv_policy: CvLinePolicy = CvLinePolicy()
    filter_pipeline: GridFilterPipeline = GridFilterPipeline()
    fusion_weights: FusionWeights = FusionWeights()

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
        from adapters.ocr.layout.borderless import detect_borderless_grid
        from adapters.ocr.layout.ink_assign import Token

        ch_a = normalize_channel_a_segments(operators, pdf_to_px=pdf_to_px, dpi=dpi, crop_box=crop_box)
        ev_full = extract_cv_lines(
            image, tokens=tokens, dpi=dpi, max_cols=CV_MAX_COLS, max_rows=CV_MAX_ROWS, policy=self.cv_policy
        )
        comp_tables = ruled_component_tables(ev_full, image.width, image.height, tokens, pipeline=self.filter_pipeline)
        if comp_tables:
            return comp_tables

        xs, ys = [round(x) for x in ev_full.x_axes], [round(y) for y in ev_full.y_axes]
        no_ruled = not (2 <= len(xs) <= CV_MAX_COLS and 2 <= len(ys) <= CV_MAX_ROWS)
        is_frame = (not no_ruled) and is_outer_drawing_frame(xs, ys, image.width, image.height)
        if no_ruled or is_frame:
            if ch_a.status == "ok" and len(ch_a.x_axes_px) >= 2 and len(ch_a.y_axes_px) >= 2:
                axs, ays = [round(x) for x in ch_a.x_axes_px], [round(y) for y in ch_a.y_axes_px]
                vh, vv = _vec_prob_grid(ch_a.segments, axs, ays)
                hs, vs = score_grid_edges([float(x) for x in axs], [float(y) for y in ays], vec_h_probs=vh, vec_v_probs=vv, vec_observed=True, tokens=tokens, weights=self.fusion_weights)
                tiling = solve_rectangular_tiling(hs, vs, gamma_cont=self.fusion_weights.gamma_cont)
                if passes_table_quality_gate(tiling.rectangles, axs, ays, tokens, v_probs=vv, policy=self.filter_pipeline.quality_policy):
                    cells = [dict(rows=[r0, r1], columns=[c0, c1], readings={}, box=[axs[c0], ays[r0], axs[c1], ays[r1]]) for r0, r1, c0, c1 in tiling.rectangles]
                    return [(axs, ays, cells, dict(vertical=vv, horizontal=vh, recovered=[], solver=f"vec_{tiling.backend}", degraded_grid=tiling.degraded_grid, branch_b=ev_full.branch_b_summary))]
            # Borderless fallback reusing quality_gate so collapsed mega-grids never slip through.
            norm_toks = [t if hasattr(t, "box") else Token(token_id=t[0], box=tuple(float(v) for v in t[1]), text=str(t[2])) for t in tokens]
            bl = detect_borderless_grid(norm_toks, (0.0, 0.0, float(image.width), float(image.height)))
            if bl.status == "ok" and len(bl.x_axes) >= 3 and len(bl.y_axes) >= 3:
                bxs, bys = [round(x) for x in bl.x_axes], [round(y) for y in bl.y_axes]
                hs, vs = score_grid_edges([float(x) for x in bxs], [float(y) for y in bys], ws_h_probs=bl.h_probs, ws_v_probs=bl.v_probs, tokens=norm_toks, weights=self.fusion_weights)
                tiling = solve_rectangular_tiling(hs, vs, gamma_cont=self.fusion_weights.gamma_cont)
                if passes_table_quality_gate(tiling.rectangles, bxs, bys, norm_toks, policy=self.filter_pipeline.quality_policy):
                    cells = [dict(rows=[r0, r1], columns=[c0, c1], readings={}, box=[bxs[c0], bys[r0], bxs[c1], bys[r1]]) for r0, r1, c0, c1 in tiling.rectangles]
                    return [(bxs, bys, cells, dict(vertical=bl.v_probs, horizontal=bl.h_probs, recovered=[], solver=f"borderless_{tiling.backend}", degraded_grid=tiling.degraded_grid, branch_b={}))]
            return []

        h_s, v_s = score_grid_edges([float(x) for x in xs], [float(y) for y in ys], cv_h_probs=ev_full.h_probs, cv_v_probs=ev_full.v_probs, tokens=tokens, weights=self.fusion_weights)
        tiling = solve_rectangular_tiling(h_s, v_s, gamma_cont=self.fusion_weights.gamma_cont)
        if not passes_table_quality_gate(tiling.rectangles, xs, ys, tokens, v_probs=ev_full.v_probs, policy=self.filter_pipeline.quality_policy):
            return []
        cells = [dict(rows=[r0, r1], columns=[c0, c1], readings={}, box=[xs[c0], ys[r0], xs[c1], ys[r1]]) for r0, r1, c0, c1 in tiling.rectangles]
        return [(xs, ys, cells, dict(vertical=ev_full.v_probs, horizontal=ev_full.h_probs, recovered=[], solver=tiling.backend, degraded_grid=tiling.degraded_grid, branch_b=ev_full.branch_b_summary))]

    def recognize(self, **kwargs: Any) -> tuple[dict[str, Any], list[EvidenceBundle]]:
        """Delegate full `tsr-grid/1` recognition with Channel C and `verify_tsr_grid`."""
        from adapters.ocr.layout.ruled import recognize_table_grid

        return recognize_table_grid(**kwargs)


__all__ = ["TableRecognitionPipeline"]
