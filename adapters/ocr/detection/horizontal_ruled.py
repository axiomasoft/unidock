"""Horizontal-rule-bounded borderless-column table detector."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from adapters.ocr.detection.borderless import (
    _column_alignment_mad,
    _compute_word_gap,
    _find_breuel_rivers,
    _group_lines,
    _median,
    _tok_box,
)
from adapters.ocr.detection.config import HorizontalRuledTablePolicy, QualityGatePolicy
from adapters.ocr.detection.filters.quality_gate import (
    passes_borderless_row_density,
    passes_table_quality_gate,
)
from adapters.ocr.detection.milp.milp_tiling import score_grid_edges, solve_rectangular_tiling


def _cluster_wide_rules(
    ev_full: Any,
    width: float,
    policy: HorizontalRuledTablePolicy,
) -> list[float]:
    min_w = policy.min_rule_width_ratio * max(1.0, width)
    segs = [
        s
        for s in getattr(ev_full, "segments", ())
        if getattr(s, "orientation", None) == "H" and (float(s.x1) - float(s.x0)) >= min_w
    ]
    raw_axes = [float(y) for y in getattr(ev_full, "y_axes", ())]
    if raw_axes and segs:
        ys = sorted({y for y in raw_axes if any(abs(0.5 * (float(s.y0) + float(s.y1)) - y) <= 8.0 for s in segs)})
    else:
        ys = sorted(0.5 * (float(s.y0) + float(s.y1)) for s in segs)
    if not ys:
        return []
    clusters: list[list[float]] = [[ys[0]]]
    for y in ys[1:]:
        if y - clusters[-1][-1] <= 8.0:
            clusters[-1].append(y)
        else:
            clusters.append([y])
    return [sum(c) / len(c) for c in clusters]


def _split_rule_runs(
    y_rules: Sequence[float],
    max_gap: float,
    min_rules: int,
) -> list[list[float]]:
    if not y_rules:
        return []
    runs: list[list[float]] = [[y_rules[0]]]
    for y in y_rules[1:]:
        if y - runs[-1][-1] <= max_gap:
            runs[-1].append(y)
        else:
            runs.append([y])
    return [r for r in runs if len(r) >= min_rules]


def _collect_band_tokens(
    tokens: Sequence[Any],
    y_first: float,
    y_last: float,
    h_med: float,
    policy: HorizontalRuledTablePolicy,
) -> tuple[float, list[Any]] | None:
    inside = [t for t in tokens if y_first <= 0.5 * (_tok_box(t)[1] + _tok_box(t)[3]) <= y_last + 2.0]
    above = [t for t in tokens if 0.5 * (_tok_box(t)[1] + _tok_box(t)[3]) < y_first]
    top_toks: list[Any] = []
    y_top = y_first
    if above:
        above_lines = _group_lines(above, h_med)
        cur_y0 = y_first
        for ln in reversed(above_lines):
            ln_y1 = max(_tok_box(t)[3] for t in ln)
            ln_y0 = min(_tok_box(t)[1] for t in ln)
            if cur_y0 - ln_y1 > policy.first_row_wrap_gap_factor * max(h_med, 1.0):
                break
            top_toks.extend(ln)
            cur_y0 = ln_y0
            y_top = max(0.0, ln_y0 - 4.0)
    band = top_toks + inside
    if len(band) < 6:
        return None
    return y_top, band


def _build_candidate_grid(
    band: Sequence[Any],
    y_top: float,
    run_rules: Sequence[float],
    h_med: float,
    policy: HorizontalRuledTablePolicy,
    quality_policy: QualityGatePolicy,
    fusion_weights: Any = None,
) -> tuple[Any, ...] | None:
    lines = _group_lines(band, h_med)
    if len(lines) < 2:
        return None
    s_word = _compute_word_gap(lines)
    x_min = min(_tok_box(t)[0] for t in band) - 4.0
    x_max = max(_tok_box(t)[2] for t in band) + 4.0
    min_river = max(4.0, policy.min_river_width_factor * s_word)
    rivers = _find_breuel_rivers(lines, x_min, x_max, min_river)
    if not rivers:
        return None
    x_axes = [x_min, *(0.5 * (a + b) for a, b in rivers), x_max]
    mad_val = _column_alignment_mad(lines, x_axes)
    if mad_val > policy.max_col_mad_factor * max(h_med, 1.0):
        return None

    y_axes = [y_top, *run_rules] if (run_rules[0] - y_top) >= max(h_med * 0.8, 8.0) else list(run_rules)
    if len(y_axes) < 3:
        return None
    first_river = rivers[0]
    river_x = 0.5 * (first_river[0] + first_river[1])
    both_indices: list[int] = []
    for ri, (r0, r1) in enumerate(zip(y_axes, y_axes[1:], strict=False)):
        r_toks = [t for t in band if r0 <= 0.5 * (_tok_box(t)[1] + _tok_box(t)[3]) < r1]
        has_l = any(0.5 * (_tok_box(t)[0] + _tok_box(t)[2]) < river_x for t in r_toks)
        has_r = any(0.5 * (_tok_box(t)[0] + _tok_box(t)[2]) >= river_x for t in r_toks)
        if has_l and has_r:
            both_indices.append(ri)
    if len(both_indices) < policy.min_left_col_rows:
        return None
    y_axes = y_axes[both_indices[0] : both_indices[-1] + 2]
    if len(y_axes) < 3:
        return None
    band = [t for t in band if y_axes[0] - 2.0 <= 0.5 * (_tok_box(t)[1] + _tok_box(t)[3]) <= y_axes[-1] + 2.0]

    xs = [round(x) for x in x_axes]
    ys = [round(y) for y in y_axes]
    n_rows, n_cols = len(ys) - 1, len(xs) - 1
    h_probs = tuple(tuple(0.92 for _ in range(n_cols)) for _ in range(n_rows + 1))
    v_probs = tuple(tuple([0.85] + [0.76] * max(0, n_cols - 1) + [0.85]) for _ in range(n_rows))
    from adapters.ocr.detection.milp.milp_tiling import FusionWeights

    fw = fusion_weights if fusion_weights is not None else FusionWeights()
    h_s, v_s = score_grid_edges(
        [float(x) for x in xs],
        [float(y) for y in ys],
        cv_h_probs=h_probs,
        cv_v_probs=v_probs,
        tokens=band,
        weights=fw,
    )
    tiling = solve_rectangular_tiling(h_s, v_s, gamma_cont=fw.gamma_cont)
    if not passes_table_quality_gate(tiling.rectangles, xs, ys, band, v_probs=v_probs, policy=quality_policy):
        return None
    if not passes_borderless_row_density(tiling.rectangles, xs, ys, band, quality_policy):
        return None
    cells = [
        dict(rows=[r0, r1], columns=[c0, c1], readings={}, box=[xs[c0], ys[r0], xs[c1], ys[r1]])
        for r0, r1, c0, c1 in tiling.rectangles
    ]
    return (
        xs,
        ys,
        cells,
        dict(
            vertical=v_probs,
            horizontal=h_probs,
            recovered=[],
            solver=f"hruled_{tiling.backend}",
            degraded_grid=tiling.degraded_grid,
            branch_b={},
        ),
    )


_DEFAULT_HORIZONTAL_RULED_POLICY = HorizontalRuledTablePolicy()
_DEFAULT_QUALITY_GATE_POLICY = QualityGatePolicy()


def detect_horizontal_ruled_table(
    ev_full: Any,
    tokens: Sequence[Any],
    width: int,
    height: int,
    *,
    policy: HorizontalRuledTablePolicy = _DEFAULT_HORIZONTAL_RULED_POLICY,
    quality_policy: QualityGatePolicy = _DEFAULT_QUALITY_GATE_POLICY,
    fusion_weights: Any = None,
) -> list[tuple[Any, ...]]:
    """Detect borderless-column tables separated by repeated full-width horizontal rules."""
    if len(getattr(ev_full, "x_axes", ())) >= 2 or len(getattr(ev_full, "y_axes", ())) < policy.min_rules:
        return []
    if len(tokens) < 6:
        return []
    y_rules = _cluster_wide_rules(ev_full, float(width), policy)
    if len(y_rules) < policy.min_rules:
        return []
    h_med = _median([_tok_box(t)[3] - _tok_box(t)[1] for t in tokens if _tok_box(t)[3] > _tok_box(t)[1]], default=12.0)
    max_gap = max(policy.max_rule_gap_factor * h_med, 0.25 * float(height))
    out: list[tuple[Any, ...]] = []
    for run in _split_rule_runs(y_rules, max_gap, policy.min_rules):
        band_info = _collect_band_tokens(tokens, run[0], run[-1], h_med, policy)
        if band_info is None:
            continue
        y_top, band = band_info
        cand = _build_candidate_grid(band, y_top, run, h_med, policy, quality_policy, fusion_weights=fusion_weights)
        if cand is not None:
            out.append(cand)
    out.sort(key=lambda t: (t[1][0], t[0][0]))
    return out


__all__ = ["detect_horizontal_ruled_table"]
