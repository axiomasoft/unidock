"""Locally-tilted vertical line probes and band-local short vertical divider recovery."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from adapters.ocr.layout.cv_morph import _cluster_coords, _token_cut_ratio

SHEAR_SLOPES: tuple[float, ...] = (-0.020, -0.015, -0.010, -0.005, 0.0, 0.005, 0.010, 0.015, 0.020)


def sheared_v_prob(
    raw_ink: bytes,
    w: int,
    h: int,
    x0: float,
    y0: float,
    y1: float,
    *,
    slope: float = 0.0,
    y_mid: float = 0.0,
) -> float:
    """Compute vertical stroke probability tracked along a slanted line `x(y) = x0 + slope*(y - y_mid)`."""
    iy0 = max(0, int(round(y0)))
    iy1 = min(h, int(round(y1)))
    span = iy1 - iy0
    if span <= 4:
        return 0.0
    hits = 0
    max_gap = 0
    cur_gap = 0
    for y in range(iy0, iy1):
        cx = int(round(x0 + slope * (y - y_mid)))
        hit = False
        row = y * w
        for dx in (-2, -1, 0, 1, 2):
            xx = cx + dx
            if 0 <= xx < w and raw_ink[row + xx] == 0:
                hit = True
                break
        if hit:
            hits += 1
            if cur_gap > max_gap:
                max_gap = cur_gap
            cur_gap = 0
        else:
            cur_gap += 1
    if cur_gap > max_gap:
        max_gap = cur_gap
    ratio = hits / span
    if ratio >= 0.72:
        return min(0.99, 0.78 + 0.21 * ratio)
    if ratio >= 0.45 and max_gap <= max(10, int(0.25 * span)):
        return min(0.88, 0.48 + 0.42 * ratio)
    return max(0.0, 0.45 * ratio)


def _sharp_slanted_columns(
    raw_ink: bytes,
    w: int,
    h: int,
    y_top: int,
    y_bot: int,
    *,
    slope: float,
    min_ratio: float,
    tol: float,
    require_continuous_run: int = 0,
) -> tuple[list[float], int]:
    span = y_bot - y_top
    if span < 14:
        return [], 0
    y_mid = 0.5 * (y_top + y_bot)
    min_hits = max(12, int(span * min_ratio))
    proj = [0] * w
    longest_run = [0] * w if require_continuous_run > 0 else []
    cur_run = [0] * w if require_continuous_run > 0 else []
    for y in range(y_top, y_bot):
        row = y * w
        shift = slope * (y - y_mid)
        for x0 in range(w):
            xx = int(round(x0 + shift))
            hit = 0 <= xx < w and raw_ink[row + xx] == 0
            if hit:
                proj[x0] += 1
                if require_continuous_run > 0:
                    cur_run[x0] += 1
                    if cur_run[x0] > longest_run[x0]:
                        longest_run[x0] = cur_run[x0]
            elif require_continuous_run > 0:
                cur_run[x0] = 0
    band_proj = [max(proj[max(0, x - 1) : min(w, x + 2)]) for x in range(w)]
    hits: list[float] = []
    for x in range(w):
        val = band_proj[x]
        if val < min_hits:
            continue
        if require_continuous_run > 0:
            max_r = max(longest_run[max(0, x - 1) : min(w, x + 2)])
            if max_r < require_continuous_run:
                continue
        left_n = [proj[nx] for nx in (x - 6, x - 5, x - 4) if 0 <= nx < w]
        right_n = [proj[nx] for nx in (x + 4, x + 5, x + 6) if 0 <= nx < w]
        l_avg = (sum(left_n) / len(left_n)) if left_n else 0.0
        r_avg = (sum(right_n) / len(right_n)) if right_n else 0.0
        if val >= max(float(min_hits), 2.4 * max(l_avg, r_avg)):
            hits.append(float(x))
    cols = _cluster_coords(hits, tol)
    peak_sum = sum(proj[max(0, min(w - 1, int(round(cx))))] for cx in cols)
    return cols, peak_sum


def probe_tilted_vertical_axes(
    raw_ink: bytes,
    w: int,
    h: int,
    y_axes: Sequence[float],
    existing_x: Sequence[float],
    *,
    tol: float,
) -> tuple[float, list[float]]:
    """Recover locally tilted vertical rules (`±1.15°`) when a ruled band has `< 6` vertical axes."""
    if len(y_axes) < 2:
        return 0.0, list(existing_x)
    y_top = max(0, int(round(y_axes[0])))
    y_bot = min(h, int(round(y_axes[-1])))
    span = y_bot - y_top
    if span < 60 or len(existing_x) >= 6:
        return 0.0, list(existing_x)

    best_slope = 0.0
    best_cols: list[float] = []
    best_rank = (len(existing_x), -1)
    min_run = max(20, int(span * 0.25))
    for slope in SHEAR_SLOPES:
        cols, peak_sum = _sharp_slanted_columns(
            raw_ink, w, h, y_top, y_bot, slope=slope, min_ratio=0.55, tol=max(tol, 5.0),
            require_continuous_run=min_run,
        )
        if len(cols) > 12:
            continue
        rank = (len(cols), peak_sum)
        if len(cols) >= 3 and rank > best_rank:
            best_rank = rank
            best_slope = slope
            best_cols = cols
    if len(best_cols) < 3 or len(best_cols) <= len(existing_x):
        return 0.0, list(existing_x)
    merged = _cluster_coords([*existing_x, *best_cols], max(tol, 5.0))
    return best_slope, merged


def probe_band_vertical_axes(
    raw_ink: bytes,
    w: int,
    h: int,
    y_axes: Sequence[float],
    existing_x: Sequence[float],
    *,
    tol: float,
    tokens: Sequence[Any] = (),
) -> list[float]:
    """Recover continuous short vertical dividers in header bands and 2-row continuation tables."""
    if len(y_axes) < 2:
        return list(existing_x)
    added: list[float] = []
    n_rows = len(y_axes) - 1
    bands: list[tuple[int, int, tuple[float, ...]]] = []
    if n_rows <= 4:
        bands.append((max(0, int(round(y_axes[0]))), min(h, int(round(y_axes[-1]))), (-0.010, 0.0, 0.010)))
    # Only probe individual header rows when existing_x has a wide unsplit gap (> 38% of table width).
    has_wide_gap = len(existing_x) < 3
    if len(existing_x) >= 2:
        t_span = max(1.0, existing_x[-1] - existing_x[0])
        max_gap = max(b - a for a, b in zip(existing_x, existing_x[1:]))
        has_wide_gap = (max_gap / t_span) > 0.38
    if has_wide_gap:
        for r in range(min(3, n_rows)):
            ya, yb = int(round(y_axes[r])), int(round(y_axes[r + 1]))
            if yb - ya >= 18:
                bands.append((max(0, ya), min(h, yb), (0.0,)))
        if n_rows >= 2:
            ya0, yb2 = int(round(y_axes[0])), int(round(y_axes[2]))
            if yb2 - ya0 >= 24:
                bands.append((max(0, ya0), min(h, yb2), (-0.010, 0.0, 0.010)))
        if n_rows >= 3:
            ya0, yb3 = int(round(y_axes[0])), int(round(y_axes[3]))
            if yb3 - ya0 >= 32:
                bands.append((max(0, ya0), min(h, yb3), (0.0,)))

    for ya, yb, slopes in bands:
        span = yb - ya
        if span < 18:
            continue
        min_run = max(14, int(span * 0.68))
        best_cols: list[float] = []
        best_slope = 0.0
        best_rank = (0, -1)
        for sl in slopes:
            c_try, psum = _sharp_slanted_columns(
                raw_ink, w, h, ya, yb, slope=sl, min_ratio=0.78, tol=max(tol, 5.0),
                require_continuous_run=min_run,
            )
            if 3 <= len(c_try) <= 24:
                rk = (len(c_try), psum)
                if rk > best_rank:
                    best_rank = rk
                    best_cols = c_try
                    best_slope = sl
        if not best_cols:
            continue
        y_mid_band = 0.5 * (ya + yb)
        for cx in best_cols:
            if tokens:
                vp_solid = sheared_v_prob(raw_ink, w, h, cx, float(ya), float(yb), slope=best_slope, y_mid=y_mid_band)
                if vp_solid < 0.94 and _token_cut_ratio("V", cx, float(ya), float(yb), tokens) > 0.25:
                    continue
            if not any(abs(cx - ex) <= max(tol, 6.0) for ex in existing_x) and not any(
                abs(cx - ax) <= max(tol, 6.0) for ax in added
            ):
                added.append(cx)
    if not added or len(existing_x) + len(added) > max(24, len(existing_x) + 12):
        return list(existing_x)
    return _cluster_coords([*existing_x, *added], max(tol, 4.0))
