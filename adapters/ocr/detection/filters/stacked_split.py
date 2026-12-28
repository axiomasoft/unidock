"""Stacked-table white-gap and divider-free gutter splitting (handles thin section gaps)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from adapters.common.bbox import tok_box as _tok_box
from adapters.common.bbox import tok_text as _tok_text
from adapters.ocr.detection.config import StackedSplitPolicy

_DEFAULT_STACKED_SPLIT_POLICY = StackedSplitPolicy()


def _band_has_token(xs: Sequence[int], ys: Sequence[int], r: int, tokens: Sequence[Any]) -> bool:
    return any(
        xs[0] <= 0.5 * (_tok_box(t)[0] + _tok_box(t)[2]) <= xs[-1]
        and ys[r] < 0.5 * (_tok_box(t)[1] + _tok_box(t)[3]) < ys[r + 1]
        and any(ch.isalnum() for ch in _tok_text(t))
        for t in tokens
    )


def _is_divider_free_gutter(
    xs: Sequence[int],
    ys: Sequence[int],
    v_probs: Sequence[Sequence[float]],
    r: int,
    med_h: float,
    tokens: Sequence[Any],
    policy: StackedSplitPolicy,
) -> bool:
    row_vp = v_probs[r]
    band_h = ys[r + 1] - ys[r]
    if len(row_vp) < policy.gutter_min_v_walls or r < 3 or (len(ys) - 1 - (r + 1)) < 3:
        return False
    if (
        max(float(v) for v in row_vp[1:-1]) >= policy.gutter_inner_v_max
        or band_h < policy.gutter_band_med_ratio * med_h
    ):
        return False
    n_v = len(row_vp)
    above_ratio = sum(1 for v in v_probs[r - 1] if float(v) >= 0.45) / n_v
    below_ratio = max(
        (sum(1 for v in v_probs[k] if float(v) >= 0.45) / n_v for k in (r + 1, r + 2) if k < len(v_probs)), default=0.0
    )
    if above_ratio < policy.gutter_neighbor_strong_ratio or below_ratio < policy.gutter_neighbor_strong_ratio:
        return False
    return not _band_has_token(xs, ys, r, tokens)


def _strong_interior_v_count(row_vp: Sequence[float], thresh: float = 0.60) -> int:
    return sum(1 for v in row_vp[1:-1] if float(v) >= thresh)


def _find_distinct_topology_banner(
    ys: Sequence[int],
    v_probs: Sequence[Sequence[float]],
    start_r: int,
    med_h: float,
    policy: StackedSplitPolicy,
) -> int | None:
    """Return end row index when a tall divider-free banner separates distinct-column tables."""
    n_rows = len(ys) - 1
    if start_r < 2 or start_r >= n_rows - 3:
        return None
    if len(v_probs[start_r]) < policy.gutter_min_v_walls:
        return None
    if max(float(v) for v in v_probs[start_r][1:-1]) >= policy.gutter_inner_v_max:
        return None
    end_r = start_r
    while end_r + 1 < n_rows - 3 and len(v_probs[end_r + 1]) >= policy.gutter_min_v_walls:
        if max(float(v) for v in v_probs[end_r + 1][1:-1]) >= policy.gutter_inner_v_max:
            break
        end_r += 1
    banner_h = ys[end_r + 1] - ys[start_r]
    if banner_h < policy.distinct_banner_min_h_ratio * med_h:
        return None
    below_rows = [_strong_interior_v_count(v_probs[k]) for k in (end_r + 1, end_r + 2) if k < len(v_probs)]
    if not below_rows or max(below_rows) < policy.distinct_lower_min_strong_v:
        return None
    above_counts = sorted(_strong_interior_v_count(v_probs[k]) for k in range(start_r))
    above_med = above_counts[len(above_counts) // 2]
    if max(below_rows) - above_med < policy.distinct_col_delta_min:
        return None
    return end_r


def split_stacked_tables(
    xs: list[int],
    ys: list[int],
    h_probs: list[list[float]],
    v_probs: list[list[float]],
    segments: Sequence[Any],
    tol: float,
    tokens: Sequence[Any] = (),
    *,
    policy: StackedSplitPolicy = _DEFAULT_STACKED_SPLIT_POLICY,
) -> list[tuple[list[int], list[int], list[list[float]], list[list[float]]]]:
    """Split stacked tables separated by white gaps, empty gutters, or distinct-topology banners."""
    if len(ys) < policy.min_ys or not v_probs:
        return [(xs, ys, h_probs, v_probs)]
    row_hs = sorted(ys[r + 1] - ys[r] for r in range(len(ys) - 1) if ys[r + 1] > ys[r])
    med_h = row_hs[len(row_hs) // 2] if row_hs else 20.0
    v_segs = [s for s in segments if s.orientation == "V" and xs[0] - tol <= s.x0 <= xs[-1] + tol]
    split_ranges: list[tuple[int, int]] = []
    r = 1
    while r < len(ys) - 2:
        row_vp = v_probs[r] if r < len(v_probs) else ()
        if not row_vp:
            r += 1
            continue
        band_h = ys[r + 1] - ys[r]
        if max(float(v) for v in row_vp) < policy.empty_row_max_v:
            has_v_seg = any(s.y0 < ys[r + 1] - 4 and s.y1 > ys[r] + 4 for s in v_segs)
            if band_h >= policy.gap_band_med_ratio * med_h or not has_v_seg:
                split_ranges.append((r, r))
                r += 1
                continue
        if _is_divider_free_gutter(xs, ys, v_probs, r, med_h, tokens, policy):
            split_ranges.append((r, r))
            r += 1
            continue
        banner_end = _find_distinct_topology_banner(ys, v_probs, r, med_h, policy)
        if banner_end is not None:
            split_ranges.append((r, banner_end))
            r = banner_end + 1
            continue
        r += 1
    if not split_ranges:
        return [(xs, ys, h_probs, v_probs)]
    chunks: list[tuple[list[int], list[int], list[list[float]], list[list[float]]]] = []
    start_r = 0
    for sr0, sr1 in [*split_ranges, (len(ys) - 1, len(ys) - 1)]:
        if sr0 - start_r >= 1:
            sub_y = ys[start_r : sr0 + 1]
            if len(sub_y) >= 2:
                chunks.append((list(xs), sub_y, h_probs[start_r : sr0 + 1], v_probs[start_r:sr0]))
        start_r = sr1 + 1
    return chunks if chunks else [(xs, ys, h_probs, v_probs)]


__all__ = ["split_stacked_tables"]
