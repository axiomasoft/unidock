"""Deterministic vertical column alignment: Bounded-Anchor 1D MSAC-RANSAC + Huber IRLS
+ Semi-Markov Needleman-Wunsch (`1:1`, `2:1_MERGE`, `1:2_SPLIT`, `1:0_DEL`, `0:1_INS`).
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Sequence
from dataclasses import dataclass

from adapters.ocr.pipeline.incremental import GraphLink

DEFAULT_V_SCALE_BOUNDS = (0.80, 1.25)
DEFAULT_V_SHIFT_BOUNDS = (-0.20, 0.20)
DEFAULT_V_TAU = 0.008
DEFAULT_V_MIN_INLIERS = 0.60
DEFAULT_V_CONT_MAX = 0.25
DEFAULT_V_DRIFT_MAX = 0.45

_METHOD_VERTICAL = hashlib.sha256(b"vertical-msac-huber-smnw/1").hexdigest()


@dataclass(frozen=True)
class AffineFit1D:
    scale: float
    shift: float
    inlier_ratio: float
    inlier_count: int
    total_edges: int
    rmse_inliers: float
    matched_pairs: tuple[tuple[int, int], ...]


@dataclass(frozen=True)
class AlignmentOp:
    op: str  # "1:1" | "2:1_MERGE" | "1:2_SPLIT" | "1:0_DEL" | "0:1_INS"
    left_indices: tuple[int, ...]
    right_indices: tuple[int, ...]
    cost: float
    inferred_border: bool = False
    inferred_coord: float | None = None


@dataclass(frozen=True)
class VerticalAlignResult:
    status: str  # "continuation_of" | "schema_drift_gap" | "different_table" | "GAP_LOW_INLIERS" | "blocked_by_missing_page_gap"
    is_continuation: bool
    needs_l3: bool
    gap_reason: str | None
    affine: AffineFit1D | None
    ops: tuple[AlignmentOp, ...]
    mean_cost: float
    link: GraphLink | None = None


def normalize_edges(edges: Sequence[float], *, ref_span: float | None = None) -> list[float]:
    """Normalize boundary edges to `[0, ~1]` while preserving relative scale/shift when `ref_span` is given."""
    vals = [float(v) for v in edges]
    if len(vals) < 2:
        return vals
    if ref_span is not None and ref_span > 0.0:
        return [v / ref_span for v in vals]
    if vals[0] >= -0.25 and vals[-1] <= 1.35:
        return vals
    span = vals[-1] - vals[0]
    if span <= 0.0:
        return [0.0 for _ in vals]
    return [(v - vals[0]) / span for v in vals]


def _nearest_residual(val: float, targets: Sequence[float]) -> tuple[float, int]:
    best_i = 0
    best_d = abs(val - targets[0])
    for i in range(1, len(targets)):
        d = abs(val - targets[i])
        if d < best_d:
            best_d = d
            best_i = i
    return best_d, best_i


def _msac_score(s: float, t: float, src: Sequence[float], dst: Sequence[float], tau: float) -> float:
    tau2 = tau * tau
    total = 0.0
    for x in src:
        d, _ = _nearest_residual(s * x + t, dst)
        total += d * d if d <= tau else tau2
    inv_s = 1.0 / s
    for y in dst:
        d, _ = _nearest_residual((y - t) * inv_s, src)
        total += d * d if d <= tau else tau2
    return total


def _huber_irls_1d(
    pairs: Sequence[tuple[float, float]],
    s_init: float,
    t_init: float,
    *,
    s_bounds: tuple[float, float],
    t_bounds: tuple[float, float],
    delta: float,
    iters: int = 10,
) -> tuple[float, float]:
    s, t = s_init, t_init
    if len(pairs) < 2:
        return s, t
    for _ in range(iters):
        sw = swx = swy = swxx = swxy = 0.0
        for x, y in pairs:
            r = abs(s * x + t - y)
            w = 1.0 if r <= delta else (delta / r)
            sw += w
            swx += w * x
            swy += w * y
            swxx += w * x * x
            swxy += w * x * y
        det = sw * swxx - swx * swx
        if abs(det) <= 1e-12:
            break
        s_new = (sw * swxy - swx * swy) / det
        t_new = (swy - s_new * swx) / sw
        s_new = max(s_bounds[0], min(s_bounds[1], s_new))
        t_new = max(t_bounds[0], min(t_bounds[1], t_new))
        if abs(s_new - s) < 1e-9 and abs(t_new - t) < 1e-9:
            s, t = s_new, t_new
            break
        s, t = s_new, t_new
    return s, t


def fit_affine_1d_msac(
    src_edges: Sequence[float],
    dst_edges: Sequence[float],
    *,
    s_bounds: tuple[float, float] = DEFAULT_V_SCALE_BOUNDS,
    t_bounds: tuple[float, float] = DEFAULT_V_SHIFT_BOUNDS,
    tau: float = DEFAULT_V_TAU,
) -> AffineFit1D:
    """Deterministic Bounded-Anchor 1D MSAC-RANSAC + Huber IRLS edge alignment."""
    src = [float(v) for v in src_edges]
    dst = [float(v) for v in dst_edges]
    if len(src) < 2 or len(dst) < 2:
        return AffineFit1D(1.0, 0.0, 0.0, 0, max(len(src), len(dst)), 1.0, ())

    # Candidate generation: enumerate endpoint & near-endpoint anchors plus bounded interior pairs.
    src_anchors = list(range(len(src)))
    dst_anchors = list(range(len(dst)))
    if len(src) > 12:
        step = max(1, len(src) // 10)
        src_anchors = sorted(set([0, len(src) - 1, *range(0, len(src), step)]))
    if len(dst) > 12:
        step = max(1, len(dst) // 10)
        dst_anchors = sorted(set([0, len(dst) - 1, *range(0, len(dst), step)]))

    best_s, best_t = 1.0, 0.0
    best_score = _msac_score(1.0, 0.0, src, dst, tau)

    # Also test identity-scale shift candidates from boundary alignment.
    for si in (0, len(src) - 1):
        for di in (0, len(dst) - 1):
            t = dst[di] - src[si]
            if t_bounds[0] <= t <= t_bounds[1]:
                sc = _msac_score(1.0, t, src, dst, tau)
                if sc < best_score - 1e-12:
                    best_score, best_s, best_t = sc, 1.0, t

    for idx_a, i1 in enumerate(src_anchors):
        for i2 in src_anchors[idx_a + 1 :]:
            dx = src[i2] - src[i1]
            if dx <= 1e-6:
                continue
            for idx_b, j1 in enumerate(dst_anchors):
                for j2 in dst_anchors[idx_b + 1 :]:
                    dy = dst[j2] - dst[j1]
                    if dy <= 1e-6:
                        continue
                    s = dy / dx
                    if not (s_bounds[0] <= s <= s_bounds[1]):
                        continue
                    t = dst[j1] - s * src[i1]
                    if not (t_bounds[0] <= t <= t_bounds[1]):
                        continue
                    sc = _msac_score(s, t, src, dst, tau)
                    if sc < best_score - 1e-12:
                        best_score, best_s, best_t = sc, s, t

    # Collect inlier pairs for Huber IRLS refinement.
    pairs: list[tuple[float, float]] = []
    matched: list[tuple[int, int]] = []
    for i, x in enumerate(src):
        d, j = _nearest_residual(best_s * x + best_t, dst)
        if d <= tau * 1.5:
            pairs.append((x, dst[j]))
            matched.append((i, j))

    s_ref, t_ref = _huber_irls_1d(pairs, best_s, best_t, s_bounds=s_bounds, t_bounds=t_bounds, delta=tau * 0.5)

    # Re-evaluate final symmetric inlier counts.
    final_pairs: list[tuple[int, int]] = []
    sq_errs: list[float] = []
    for i, x in enumerate(src):
        d, j = _nearest_residual(s_ref * x + t_ref, dst)
        if d <= tau:
            final_pairs.append((i, j))
            sq_errs.append(d * d)
    dst_inliers = 0
    for y in dst:
        d, _ = _nearest_residual((y - t_ref) / s_ref, src)
        if d <= tau:
            dst_inliers += 1

    total = len(src) + len(dst)
    inliers = len(final_pairs) + dst_inliers
    ratio = inliers / total if total > 0 else 0.0
    rmse = math.sqrt(sum(sq_errs) / len(sq_errs)) if sq_errs else tau
    return AffineFit1D(
        scale=round(s_ref, 6),
        shift=round(t_ref, 6),
        inlier_ratio=round(ratio, 6),
        inlier_count=inliers,
        total_edges=total,
        rmse_inliers=round(rmse, 6),
        matched_pairs=tuple(final_pairs),
    )


def _interval_cost(a: tuple[float, float], b: tuple[float, float], ta: str = "", tb: str = "") -> float:
    wa = max(1e-6, a[1] - a[0])
    wb = max(1e-6, b[1] - b[0])
    overlap = max(0.0, min(a[1], b[1]) - max(a[0], b[0]))
    union = max(a[1], b[1]) - min(a[0], b[0])
    iou = overlap / union if union > 1e-9 else 0.0
    width_pen = abs(wa - wb) / max(wa, wb)
    cost = 0.65 * (1.0 - iou) + 0.35 * width_pen
    if ta and tb and ta != tb and "empty" not in (ta, tb):
        cost += 0.25
    return cost


def semi_markov_nw_align(
    left_intervals: Sequence[tuple[float, float]],
    right_intervals: Sequence[tuple[float, float]],
    *,
    left_types: Sequence[str] = (),
    right_types: Sequence[str] = (),
    indel_cost: float = 0.85,
    merge_split_penalty: float = 0.14,
) -> tuple[tuple[AlignmentOp, ...], float]:
    """Semi-Markov Needleman-Wunsch supporting `1:1`, `2:1_MERGE`, `1:2_SPLIT`, `1:0_DEL`, `0:1_INS`."""
    m, n = len(left_intervals), len(right_intervals)
    if m == 0 and n == 0:
        return (), 0.0
    inf = 1e9
    dp = [[inf] * (n + 1) for _ in range(m + 1)]
    back: dict[tuple[int, int], tuple[int, int, AlignmentOp]] = {}
    dp[0][0] = 0.0

    for i in range(m + 1):
        for j in range(n + 1):
            cur = dp[i][j]
            if cur >= inf:
                continue
            # 1:0 deletion
            if i < m and cur + indel_cost < dp[i + 1][j]:
                dp[i + 1][j] = cur + indel_cost
                back[(i + 1, j)] = (i, j, AlignmentOp("1:0_DEL", (i,), (), indel_cost))
            # 0:1 insertion
            if j < n and cur + indel_cost < dp[i][j + 1]:
                dp[i][j + 1] = cur + indel_cost
                back[(i, j + 1)] = (i, j, AlignmentOp("0:1_INS", (), (j,), indel_cost))
            # 1:1 match
            if i < m and j < n:
                lt = left_types[i] if i < len(left_types) else ""
                rt = right_types[j] if j < len(right_types) else ""
                c = _interval_cost(left_intervals[i], right_intervals[j], lt, rt)
                if cur + c < dp[i + 1][j + 1]:
                    dp[i + 1][j + 1] = cur + c
                    back[(i + 1, j + 1)] = (i, j, AlignmentOp("1:1", (i,), (j,), round(c, 6)))
            # 2:1_MERGE (two left intervals merged into one right interval -> inferred_border=True)
            if i + 1 < m and j < n:
                merged_l = (left_intervals[i][0], left_intervals[i + 1][1])
                c = _interval_cost(merged_l, right_intervals[j]) + merge_split_penalty
                if cur + c < dp[i + 2][j + 1]:
                    dp[i + 2][j + 1] = cur + c
                    inferred = round(left_intervals[i][1], 6)
                    back[(i + 2, j + 1)] = (
                        i,
                        j,
                        AlignmentOp("2:1_MERGE", (i, i + 1), (j,), round(c, 6), True, inferred),
                    )
            # 1:2_SPLIT (one left interval split into two right intervals)
            if i < m and j + 1 < n:
                merged_r = (right_intervals[j][0], right_intervals[j + 1][1])
                c = _interval_cost(left_intervals[i], merged_r) + merge_split_penalty
                if cur + c < dp[i + 1][j + 2]:
                    dp[i + 1][j + 2] = cur + c
                    inferred = round(right_intervals[j][1], 6)
                    back[(i + 1, j + 2)] = (
                        i,
                        j,
                        AlignmentOp("1:2_SPLIT", (i,), (j, j + 1), round(c, 6), True, inferred),
                    )

    ops: list[AlignmentOp] = []
    ci, cj = m, n
    while (ci, cj) != (0, 0):
        pi, pj, op = back[(ci, cj)]
        ops.append(op)
        ci, cj = pi, pj
    ops.reverse()
    mean_cost = dp[m][n] / max(1, len(ops))
    return tuple(ops), round(mean_cost, 6)


def align_columns_vertical(
    left_x: Sequence[float],
    right_x: Sequence[float],
    *,
    left_types: Sequence[str] = (),
    right_types: Sequence[str] = (),
    blocked_by_gap: bool = False,
    snap: str | None = None,
    src_ref: str | None = None,
    dst_ref: str | None = None,
    s_bounds: tuple[float, float] = DEFAULT_V_SCALE_BOUNDS,
    t_bounds: tuple[float, float] = DEFAULT_V_SHIFT_BOUNDS,
    tau: float = DEFAULT_V_TAU,
    min_inliers: float = DEFAULT_V_MIN_INLIERS,
    cost_cont_max: float = DEFAULT_V_CONT_MAX,
    cost_drift_max: float = DEFAULT_V_DRIFT_MAX,
) -> VerticalAlignResult:
    """Align vertical table column boundaries across page P and P+1."""
    if blocked_by_gap:
        return VerticalAlignResult(
            status="blocked_by_missing_page_gap",
            is_continuation=False,
            needs_l3=False,
            gap_reason="missing_page_gap",
            affine=None,
            ops=(),
            mean_cost=1.0,
        )
    if len(left_x) < 2 or len(right_x) < 2:
        return VerticalAlignResult("different_table", False, False, None, None, (), 1.0)

    raw_max = max(max(left_x), max(right_x))
    raw_min = min(min(left_x), min(right_x))
    if raw_max <= 1.35 and raw_min >= -0.25:
        lx, rx = [float(v) for v in left_x], [float(v) for v in right_x]
    else:
        # Use left page span as common reference so true zoom/shift remain measurable.
        left_origin = float(left_x[0])
        left_span = max(1.0, float(left_x[-1]) - left_origin)
        lx = [(float(v) - left_origin) / left_span for v in left_x]
        rx = [(float(v) - left_origin) / left_span for v in right_x]

    fit = fit_affine_1d_msac(lx, rx, s_bounds=s_bounds, t_bounds=t_bounds, tau=tau)
    if fit.inlier_ratio < min_inliers:
        return VerticalAlignResult(
            status="GAP_LOW_INLIERS",
            is_continuation=False,
            needs_l3=True,
            gap_reason="GAP_LOW_INLIERS",
            affine=fit,
            ops=(),
            mean_cost=1.0,
        )

    lx_mapped = [fit.scale * x + fit.shift for x in lx]
    l_iv = [(lx_mapped[i], lx_mapped[i + 1]) for i in range(len(lx_mapped) - 1)]
    r_iv = [(rx[j], rx[j + 1]) for j in range(len(rx) - 1)]
    ops, mean_cost = semi_markov_nw_align(l_iv, r_iv, left_types=left_types, right_types=right_types)

    if mean_cost <= cost_cont_max:
        link = None
        if snap and src_ref and dst_ref:
            link = GraphLink(
                src=snap,
                a=src_ref,
                dst=snap,
                b=dst_ref,
                relation="continuation_of",
                method=_METHOD_VERTICAL,
                certainty=round(max(0.0, min(1.0, 1.0 - mean_cost)), 6),
            )
        return VerticalAlignResult("continuation_of", True, False, None, fit, ops, mean_cost, link)
    if mean_cost <= cost_drift_max:
        return VerticalAlignResult("schema_drift_gap", False, True, "schema_drift_gap", fit, ops, mean_cost)
    return VerticalAlignResult("different_table", False, False, None, fit, ops, mean_cost)
