"""Table quality gate rejecting collapsed mega-grids, stamp strips, and sliver columns."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from adapters.common.bbox import tok_box as _tok_box
from adapters.ocr.detection.config import QualityGatePolicy

_DEFAULT_QUALITY_GATE_POLICY = QualityGatePolicy()


def _tok_center(tok: Any) -> tuple[float, float]:
    b = _tok_box(tok)
    return 0.5 * (b[0] + b[2]), 0.5 * (b[1] + b[3])


def _is_collapsed_mega_grid(rects: Sequence[tuple[int, int, int, int]], n_rows: int, policy: QualityGatePolicy) -> bool:
    if n_rows >= policy.mega_min_rows and len(rects) <= policy.mega_max_rects:
        return True
    if n_rows < 4:
        return False
    max_rs = max((r1 - r0 for r0, r1, _c0, _c1 in rects), default=0)
    return max_rs > policy.mega_rowspan_frac * n_rows and len(rects) <= policy.mega_max_rects


def _is_two_row_phantom(
    xs: Sequence[int], v_probs: Sequence[Sequence[float]] | None, policy: QualityGatePolicy
) -> bool:
    if not v_probs or len(xs) < 2:
        return False
    total_w = max(1.0, float(xs[-1] - xs[0]))
    if any((xs[c + 1] - xs[c]) < policy.sliver_col_width_frac * total_w for c in range(len(xs) - 1)):
        return True
    left_max = max((float(row[0]) for row in v_probs if row), default=0.0)
    right_max = max((float(row[-1]) for row in v_probs if row), default=0.0)
    return left_max < policy.two_row_outer_v_min or right_max < policy.two_row_outer_v_min


def passes_table_quality_gate(
    rects: Sequence[tuple[int, int, int, int]],
    xs: Sequence[int],
    ys: Sequence[int],
    tokens: Sequence[Any],
    *,
    v_probs: Sequence[Sequence[float]] | None = None,
    policy: QualityGatePolicy = _DEFAULT_QUALITY_GATE_POLICY,
) -> bool:
    """Reject degenerate 1-cell grids, collapsed mega-grids, 2-row stamp artifacts, and empty grids."""
    if len(rects) <= 1:
        return False
    n_rows = max(0, len(ys) - 1)
    if _is_collapsed_mega_grid(rects, n_rows, policy):
        return False
    if n_rows == 2 and _is_two_row_phantom(xs, v_probs, policy):
        return False
    if not tokens:
        if len(ys) == 2 and v_probs:
            row0 = v_probs[0]
            return sum(1 for c in range(1, max(1, len(row0) - 1)) if float(row0[c]) >= 0.65) >= 2
        return True
    centers = [_tok_center(t) for t in tokens]
    pop_cells = sum(
        1 for r0, r1, c0, c1 in rects if any(xs[c0] <= cx <= xs[c1] and ys[r0] <= cy <= ys[r1] for cx, cy in centers)
    )
    if len(ys) == 2:
        if pop_cells < policy.min_single_row_pop:
            return False
        if v_probs and v_probs[0]:
            row0 = v_probs[0]
            if sum(1 for c in range(1, max(1, len(row0) - 1)) if float(row0[c]) >= 0.65) < 2:
                return False
    if pop_cells < policy.min_pop_cells:
        return False
    return not (len(rects) >= 12 and (pop_cells / len(rects)) < policy.min_large_pop_ratio)


def passes_borderless_row_density(
    rects: Sequence[tuple[int, int, int, int]],
    xs: Sequence[int],
    ys: Sequence[int],
    band: Sequence[Any],
    policy: QualityGatePolicy = _DEFAULT_QUALITY_GATE_POLICY,
) -> bool:
    """Reject title-page bands where most rows populate only a single column."""
    row_pop_cols: dict[int, set[int]] = {}
    for r0, r1, c0, c1 in rects:
        if any(
            xs[c0] <= 0.5 * (_tok_box(t)[0] + _tok_box(t)[2]) <= xs[c1]
            and ys[r0] <= 0.5 * (_tok_box(t)[1] + _tok_box(t)[3]) <= ys[r1]
            for t in band
        ):
            row_pop_cols.setdefault(r0, set()).add(c0)
    if not row_pop_cols:
        return False
    multi_rows = sum(1 for cols_set in row_pop_cols.values() if len(cols_set) >= 2)
    min_req = min(policy.borderless_min_multi_col_rows, len(row_pop_cols))
    return multi_rows >= min_req and (multi_rows / len(row_pop_cols)) >= policy.borderless_min_multi_col_row_ratio


__all__ = ["passes_borderless_row_density", "passes_table_quality_gate"]
