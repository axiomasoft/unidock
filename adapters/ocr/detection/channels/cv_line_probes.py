"""Slanted vertical rule probability and local band/gap column probes for CV line extraction."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from adapters.common.bbox import token_cut_ratio as _token_cut_ratio
from adapters.ocr.detection.channels.cv_morph import _cluster_coords
from adapters.ocr.detection.config import CvLinePolicy

DEFAULT_CV_POLICY = CvLinePolicy()
SHEAR_SLOPES = DEFAULT_CV_POLICY.shear_slopes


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
    """Compute vertical stroke probability along a slanted line `x(y) = x0 + slope*(y - y_mid)`."""
    iy0, iy1 = max(0, int(round(y0))), min(h, int(round(y1)))
    span = iy1 - iy0
    if span <= 4:
        return 0.0
    hits = max_gap = cur_gap = 0
    for y in range(iy0, iy1):
        cx, row = int(round(x0 + slope * (y - y_mid))), y * w
        if any(0 <= cx + dx < w and raw_ink[row + cx + dx] == 0 for dx in (-2, -1, 0, 1, 2)):
            hits += 1
            max_gap = max(max_gap, cur_gap)
            cur_gap = 0
        else:
            cur_gap += 1
    max_gap = max(max_gap, cur_gap)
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
    x_lo: int = 0,
    x_hi: int | None = None,
) -> tuple[list[float], int]:
    span = y_bot - y_top
    if span < 14:
        return [], 0
    lo_x = max(0, x_lo)
    hi_x = w if x_hi is None else min(w, x_hi)
    if hi_x - lo_x < 12:
        return [], 0
    y_mid = 0.5 * (y_top + y_bot)
    min_hits = max(12, int(span * min_ratio))
    proj = [0] * w
    longest_run = [0] * w if require_continuous_run > 0 else []
    try:
        import numpy as np

        img = np.frombuffer(raw_ink, dtype=np.uint8).reshape(h, w) == 0
        ys = np.arange(y_top, y_bot, dtype=np.int32)
        shifts = np.rint(slope * (ys - y_mid)).astype(np.int32)
        xs = np.arange(lo_x, hi_x, dtype=np.int32)
        xx = xs[None, :] + shifts[:, None]
        valid = (xx >= 0) & (xx < w)
        safe_x = np.clip(xx, 0, w - 1)
        hits_2d = valid & img[ys[:, None], safe_x]
        proj_sub = hits_2d.sum(axis=0).tolist()
        proj[lo_x:hi_x] = proj_sub
        if require_continuous_run > 0:
            cur = np.zeros(hi_x - lo_x, dtype=np.int32)
            best = np.zeros(hi_x - lo_x, dtype=np.int32)
            for row_hits in hits_2d:
                cur = np.where(row_hits, cur + 1, 0)
                best = np.maximum(best, cur)
            longest_run[lo_x:hi_x] = best.tolist()
    except Exception:
        cur_run = [0] * w if require_continuous_run > 0 else []
        for y in range(y_top, y_bot):
            row, shift = y * w, slope * (y - y_mid)
            for x0 in range(lo_x, hi_x):
                xx = int(round(x0 + shift))
                if 0 <= xx < w and raw_ink[row + xx] == 0:
                    proj[x0] += 1
                    if require_continuous_run > 0:
                        cur_run[x0] += 1
                        if cur_run[x0] > longest_run[x0]:
                            longest_run[x0] = cur_run[x0]
                elif require_continuous_run > 0:
                    cur_run[x0] = 0
    hits: list[float] = []
    for x in range(lo_x, hi_x):
        val = max(proj[max(0, x - 1) : min(w, x + 2)])
        if val < min_hits:
            continue
        if require_continuous_run > 0 and max(longest_run[max(0, x - 1) : min(w, x + 2)]) < require_continuous_run:
            continue
        left_n = [proj[nx] for nx in (x - 6, x - 5, x - 4) if 0 <= nx < w]
        right_n = [proj[nx] for nx in (x + 4, x + 5, x + 6) if 0 <= nx < w]
        nbr = max((sum(left_n) / len(left_n)) if left_n else 0.0, (sum(right_n) / len(right_n)) if right_n else 0.0)
        if val >= max(float(min_hits), 2.4 * nbr):
            hits.append(float(x))
    cols = _cluster_coords(hits, tol)
    return cols, sum(proj[max(0, min(w - 1, int(round(cx))))] for cx in cols)


def probe_tilted_vertical_axes(
    raw_ink: bytes,
    w: int,
    h: int,
    y_axes: Sequence[float],
    existing_x: Sequence[float],
    *,
    tol: float,
    policy: CvLinePolicy = DEFAULT_CV_POLICY,
) -> tuple[float, list[float]]:
    """Recover locally tilted vertical rules when a ruled band has `< 6` vertical axes."""
    if len(y_axes) < 2:
        return 0.0, list(existing_x)
    y_top, y_bot = max(0, int(round(y_axes[0]))), min(h, int(round(y_axes[-1])))
    span = y_bot - y_top
    if span < 60 or len(existing_x) >= 6:
        return 0.0, list(existing_x)
    best_slope, best_cols, best_rank = 0.0, [], (len(existing_x), -1)
    min_run = max(20, int(span * 0.25))
    for slope in policy.shear_slopes:
        cols, psum = _sharp_slanted_columns(
            raw_ink, w, h, y_top, y_bot, slope=slope, min_ratio=0.55, tol=max(tol, 5.0), require_continuous_run=min_run
        )
        if 3 <= len(cols) <= 12 and (len(cols), psum) > best_rank:
            best_slope, best_cols, best_rank = slope, cols, (len(cols), psum)
    if len(best_cols) < 3 or len(best_cols) <= len(existing_x):
        return 0.0, list(existing_x)
    return best_slope, _cluster_coords([*existing_x, *best_cols], max(tol, 5.0))


def _probe_wide_x_gaps(
    raw_ink: bytes,
    w: int,
    h: int,
    y_axes: Sequence[float],
    existing_x: Sequence[float],
    *,
    tol: float,
    tokens: Sequence[Any],
    policy: CvLinePolicy,
) -> list[float]:
    if len(existing_x) < 2 or len(y_axes) < 2:
        return []
    t_span = max(1.0, existing_x[-1] - existing_x[0])
    ya, yb = max(0, int(round(y_axes[0]))), min(h, int(round(y_axes[-1])))
    span = yb - ya
    if span < 20:
        return []
    y_mid = 0.5 * (ya + yb)
    added: list[float] = []
    min_run = max(20, int(span * policy.slanted_probe_min_run_ratio))
    for left_x, right_x in zip(existing_x, existing_x[1:], strict=False):
        if (right_x - left_x) / t_span <= policy.wide_gap_ratio:
            continue
        x_lo, x_hi = int(round(left_x + max(tol, 12.0))), int(round(right_x - max(tol, 12.0)))
        if x_hi - x_lo < 24:
            continue
        best_cols: list[float] = []
        best_slope, best_rank = 0.0, (0, -1)
        for sl in policy.band_slopes:
            cols, psum = _sharp_slanted_columns(
                raw_ink,
                w,
                h,
                ya,
                yb,
                slope=sl,
                min_ratio=policy.slanted_probe_min_ratio,
                tol=max(tol, 5.0),
                require_continuous_run=min_run,
                x_lo=x_lo,
                x_hi=x_hi,
            )
            if cols and (len(cols), psum) > best_rank:
                best_cols, best_slope, best_rank = cols, sl, (len(cols), psum)
        for cx in best_cols:
            vp = sheared_v_prob(raw_ink, w, h, cx, float(ya), float(yb), slope=best_slope, y_mid=y_mid)
            if vp < 0.85:
                continue
            if (
                tokens
                and vp < 0.90
                and _token_cut_ratio("V", cx, float(ya), float(yb), tokens) > policy.slanted_probe_max_cut
            ):
                continue
            if not any(abs(cx - ex) <= max(tol, 8.0) for ex in (*existing_x, *added)):
                added.append(cx)
    return added


def probe_band_vertical_axes(
    raw_ink: bytes,
    w: int,
    h: int,
    y_axes: Sequence[float],
    existing_x: Sequence[float],
    *,
    tol: float,
    tokens: Sequence[Any] = (),
    policy: CvLinePolicy = DEFAULT_CV_POLICY,
) -> list[float]:
    """Recover continuous short vertical dividers in headers, 2-row tables, and wide column gaps."""
    if len(y_axes) < 2:
        return list(existing_x)
    added = _probe_wide_x_gaps(raw_ink, w, h, y_axes, existing_x, tol=tol, tokens=tokens, policy=policy)
    n_rows = len(y_axes) - 1
    bands: list[tuple[int, int, tuple[float, ...]]] = []
    if n_rows <= 4:
        bands.append((max(0, int(round(y_axes[0]))), min(h, int(round(y_axes[-1]))), (-0.010, 0.0, 0.010)))
    merged_x = sorted((*existing_x, *added))
    has_wide_gap = len(merged_x) < 3 or (
        (
            max(b - a for a, b in zip(merged_x, merged_x[1:], strict=False))
            / max(1.0, merged_x[-1] - merged_x[0])
        )
        > policy.header_band_wide_gap_ratio
    )
    if has_wide_gap:
        for r in range(min(3, n_rows)):
            ya, yb = int(round(y_axes[r])), int(round(y_axes[r + 1]))
            if yb - ya >= 18:
                bands.append((max(0, ya), min(h, yb), (0.0,)))
        if n_rows >= 2 and (y_axes[2] - y_axes[0]) >= 24:
            bands.append((max(0, int(round(y_axes[0]))), min(h, int(round(y_axes[2]))), (-0.010, 0.0, 0.010)))
        if n_rows >= 3 and (y_axes[3] - y_axes[0]) >= 32:
            bands.append((max(0, int(round(y_axes[0]))), min(h, int(round(y_axes[3]))), (0.0,)))
    for ya, yb, slopes in bands:
        span = yb - ya
        if span < 18:
            continue
        best_cols: list[float] = []
        best_slope, best_rank = 0.0, (0, -1)
        for sl in slopes:
            c_try, psum = _sharp_slanted_columns(
                raw_ink,
                w,
                h,
                ya,
                yb,
                slope=sl,
                min_ratio=0.78,
                tol=max(tol, 5.0),
                require_continuous_run=max(14, int(span * 0.68)),
            )
            if 3 <= len(c_try) <= 24 and (len(c_try), psum) > best_rank:
                best_cols, best_slope, best_rank = c_try, sl, (len(c_try), psum)
        y_mid = 0.5 * (ya + yb)
        for cx in best_cols:
            if (
                tokens
                and sheared_v_prob(raw_ink, w, h, cx, float(ya), float(yb), slope=best_slope, y_mid=y_mid) < 0.94
                and _token_cut_ratio("V", cx, float(ya), float(yb), tokens) > 0.25
            ):
                continue
            if (
                n_rows > 4
                and tokens
                and sheared_v_prob(
                    raw_ink,
                    w,
                    h,
                    cx,
                    float(y_axes[0]),
                    float(y_axes[-1]),
                    slope=best_slope,
                    y_mid=0.5 * (y_axes[0] + y_axes[-1]),
                )
                < 0.50
                and _token_cut_ratio("V", cx, float(y_axes[0]), float(y_axes[-1]), tokens) > 0.15
            ):
                continue
            if not any(abs(cx - ex) <= max(tol, 6.0) for ex in (*existing_x, *added)):
                added.append(cx)
    if not added or len(existing_x) + len(added) > max(24, len(existing_x) + 12):
        return list(existing_x)
    return _cluster_coords([*existing_x, *added], max(tol, 4.0))


__all__ = [
    "DEFAULT_CV_POLICY",
    "SHEAR_SLOPES",
    "_sharp_slanted_columns",
    "probe_band_vertical_axes",
    "probe_tilted_vertical_axes",
    "sheared_v_prob",
]
