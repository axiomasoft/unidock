"""Composable GridFilterPipeline executing typed stages and recording StageTrace."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from adapters.ocr.contracts.grid import StageTrace
from adapters.ocr.detection.config import (
    CadFilterPolicy,
    EdgeTrimPolicy,
    PhantomAxisPolicy,
    QualityGatePolicy,
    StackedSplitPolicy,
)
from adapters.ocr.detection.filters.cad_region import is_cad_drawing_region
from adapters.ocr.detection.filters.edge_trim import trim_table_edges
from adapters.ocr.detection.filters.outer_frame import build_connected_components, is_outer_drawing_frame
from adapters.ocr.detection.filters.phantom_axes import (
    collapse_double_rule_rows,
    merge_prob_cols,
    merge_prob_rows,
    prune_phantom_axes,
)
from adapters.ocr.detection.filters.quality_gate import (
    passes_borderless_row_density,
    passes_table_quality_gate,
)
from adapters.ocr.detection.filters.stacked_split import split_stacked_tables


def _slice_probs(
    ev_probs: Sequence[Sequence[float]], r_idx: Sequence[int], c_idx: Sequence[int], *, is_h: bool
) -> list[list[float]]:
    if not ev_probs:
        return []
    if is_h:
        return [
            [
                max(
                    (float(ev_probs[ri][c]) for c in range(c0, c1) if ri < len(ev_probs) and c < len(ev_probs[ri])),
                    default=0.0,
                )
                for c0, c1 in zip(c_idx, c_idx[1:], strict=False)
            ]
            for ri in r_idx
        ]
    return [
        [
            max(
                (float(ev_probs[r][ci]) for r in range(r0, r1) if r < len(ev_probs) and ci < len(ev_probs[r])),
                default=0.0,
            )
            for ci in c_idx
        ]
        for r0, r1 in zip(r_idx, r_idx[1:], strict=False)
    ]


@dataclass(frozen=True)
class GridFilterPipeline:
    """Runs stacked_split -> edge_trim -> phantom_axes -> double_rule -> quality_gate -> cad_region."""

    edge_trim_policy: EdgeTrimPolicy = EdgeTrimPolicy()
    phantom_policy: PhantomAxisPolicy = PhantomAxisPolicy()
    stacked_policy: StackedSplitPolicy = StackedSplitPolicy()
    quality_policy: QualityGatePolicy = QualityGatePolicy()
    cad_policy: CadFilterPolicy = CadFilterPolicy()

    def filter_component(
        self,
        xs: list[int],
        ys: list[int],
        h_probs: list[list[float]],
        v_probs: list[list[float]],
        *,
        segs: Sequence[Any],
        tol: float,
        width: int,
        height: int,
        tokens: Sequence[Any],
        lines_bin: Any,
        score_fn: Any,
        solve_fn: Any,
        comp_count: int = 1,
        branch_b_summary: Any = None,
    ) -> tuple[list[tuple[Any, ...]], list[StageTrace]]:
        traces: list[StageTrace] = []
        splits = split_stacked_tables(xs, ys, h_probs, v_probs, segs, tol, tokens=tokens, policy=self.stacked_policy)
        traces.append(StageTrace("stacked_split", "split" if len(splits) > 1 else "keep", "ok", 1, len(splits)))
        tables: list[tuple[Any, ...]] = []
        for s_xs, s_ys, s_hp, s_vp in splits:
            t_xs, t_ys, t_hp, t_vp = trim_table_edges(s_xs, s_ys, s_hp, s_vp, tokens, policy=self.edge_trim_policy)
            if len(t_xs) < 2 or len(t_ys) < 2:
                traces.append(StageTrace("edge_trim", "drop", "collapsed"))
                continue
            p_xs, p_ys, p_hp, p_vp = prune_phantom_axes(t_xs, t_ys, t_hp, t_vp, tokens, policy=self.phantom_policy)
            p_xs, p_ys, p_hp, p_vp = collapse_double_rule_rows(p_xs, p_ys, p_hp, p_vp, tokens)
            if len(p_xs) < 2 or len(p_ys) < 2 or is_outer_drawing_frame(p_xs, p_ys, width, height):
                traces.append(StageTrace("outer_frame", "drop", "frame_or_empty"))
                continue
            h_s, v_s = score_fn(
                [float(x) for x in p_xs], [float(y) for y in p_ys], cv_h_probs=p_hp, cv_v_probs=p_vp, tokens=tokens
            )
            tiling = solve_fn(h_s, v_s)
            if not passes_table_quality_gate(
                tiling.rectangles, p_xs, p_ys, tokens, v_probs=p_vp, policy=self.quality_policy
            ):
                traces.append(StageTrace("quality_gate", "drop", "rejected", len(tiling.rectangles), 0))
                continue
            if is_cad_drawing_region(lines_bin, p_xs, p_ys, tiling.rectangles, tokens, policy=self.cad_policy):
                traces.append(StageTrace("cad_region", "drop", "cad_diagram", len(tiling.rectangles), 0))
                continue
            cells = [
                dict(rows=[r0, r1], columns=[c0, c1], readings={}, box=[p_xs[c0], p_ys[r0], p_xs[c1], p_ys[r1]])
                for r0, r1, c0, c1 in tiling.rectangles
            ]
            solver_tag = tiling.backend if comp_count == 1 else f"comp_{tiling.backend}"
            traces.append(StageTrace("accept", "keep", solver_tag, len(tiling.rectangles), len(cells)))
            tables.append(
                (
                    p_xs,
                    p_ys,
                    cells,
                    dict(
                        vertical=p_vp,
                        horizontal=p_hp,
                        recovered=[],
                        solver=solver_tag,
                        degraded_grid=tiling.degraded_grid,
                        branch_b=branch_b_summary,
                    ),
                )
            )
        return tables, traces


_DEFAULT_GRID_FILTER_PIPELINE = GridFilterPipeline()


def ruled_component_tables(
    ev: Any,
    width: int,
    height: int,
    tokens: Sequence[Any],
    *,
    pipeline: GridFilterPipeline = _DEFAULT_GRID_FILTER_PIPELINE,
    fusion_weights: Any = None,
):
    """Split ev.segments into independent filtered tables preserving clean CV/LSD axes."""
    from functools import partial

    from adapters.ocr.detection.channels.cv_lines import CV_MAX_COLS, CV_MAX_ROWS
    from adapters.ocr.detection.milp.milp_tiling import FusionWeights, score_grid_edges, solve_rectangular_tiling

    fw = fusion_weights if fusion_weights is not None else FusionWeights()
    score_fn = partial(score_grid_edges, weights=fw)
    solve_fn = partial(solve_rectangular_tiling, gamma_cont=fw.gamma_cont)

    ev_xs = [round(x) for x in ev.x_axes]
    ev_ys = [round(y) for y in ev.y_axes]
    segs = list(ev.segments)
    if len(ev_xs) < 2 or len(ev_ys) < 2 or not segs:
        return []
    comps, tol = build_connected_components(segs, width, height)
    tables: list[tuple[Any, ...]] = []
    for comp in comps:
        ch = [segs[i] for i in comp if segs[i].orientation == "H"]
        cv = [segs[i] for i in comp if segs[i].orientation == "V"]
        if len(ch) < 2 or len(cv) < 2:
            continue
        cx0 = min(min(s.x0 for s in ch), min(s.x0 for s in cv))
        cx1 = max(max(s.x1 for s in ch), max(s.x1 for s in cv))
        cy0 = min(min(s.y0 for s in ch), min(s.y0 for s in cv))
        cy1 = max(max(s.y1 for s in ch), max(s.y1 for s in cv))
        x_idx = [i for i, x in enumerate(ev_xs) if cx0 - tol <= x <= cx1 + tol]
        y_idx = [i for i, y in enumerate(ev_ys) if cy0 - tol <= y <= cy1 + tol]
        if len(x_idx) < 2 or len(y_idx) < 2 or len(x_idx) > CV_MAX_COLS or len(y_idx) > CV_MAX_ROWS:
            continue
        xs, ys = [ev_xs[i] for i in x_idx], [ev_ys[i] for i in y_idx]
        if is_outer_drawing_frame(xs, ys, width, height):
            continue
        found, _traces = pipeline.filter_component(
            xs,
            ys,
            _slice_probs(ev.h_probs, y_idx, x_idx, is_h=True),
            _slice_probs(ev.v_probs, y_idx, x_idx, is_h=False),
            segs=segs,
            tol=tol,
            width=width,
            height=height,
            tokens=tokens,
            lines_bin=ev.lines_bin,
            score_fn=score_fn,
            solve_fn=solve_fn,
            comp_count=len(comps),
            branch_b_summary=ev.branch_b_summary,
        )
        tables.extend(found)
    tables.sort(key=lambda t: (t[1][0], t[0][0]))
    return tables


__all__ = [
    "GridFilterPipeline",
    "build_connected_components",
    "collapse_double_rule_rows",
    "is_cad_drawing_region",
    "is_outer_drawing_frame",
    "merge_prob_cols",
    "merge_prob_rows",
    "passes_borderless_row_density",
    "passes_table_quality_gate",
    "prune_phantom_axes",
    "ruled_component_tables",
    "split_stacked_tables",
    "trim_table_edges",
]
