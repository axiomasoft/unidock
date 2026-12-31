"""Priority axis fusion (`vec->cv->tsr->ws`), log-odds edge scoring, and HiGHS MILP / DCEL tiling."""

from __future__ import annotations

import math
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from adapters.common.bbox import tok_box as _tok_box
from adapters.ocr.detection.channels.cv_lines import extract_edge_features
from adapters.ocr.detection.milp.milp_solvers import (
    _full_edges,
    _rect_to_edges,
    _solve_dcel_fallback,
    _solve_highs_milp,
    _tiling_objective,
    extract_rectangles_from_edges,
)

AXIS_MIN_SPACING_PT = 4.0
NARROW_COL_MIN_PX = 12.0
NARROW_COL_MIN_FRACTION = 0.15
TOKEN_SLICE_REJECT_RATIO = 0.20
DEFAULT_TIME_LIMIT_S = 1.5
DEFAULT_GAMMA_CONT = 0.45


@dataclass(frozen=True)
class FusionWeights:
    w_vec: float = 4.5
    w_cv: float = 2.6
    w_tsr: float = 2.2
    w_ws: float = 1.6
    bias: float = -1.2
    beta_tok: float = 7.0
    gamma_cont: float = DEFAULT_GAMMA_CONT
    edge_weights: tuple[float, ...] | None = None
    edge_bias: float = 0.0

    @classmethod
    def from_tsr_edge_model(
        cls,
        tsr_edge_model: Mapping[str, Any],
        *,
        expected_dim: int = 14,
    ) -> FusionWeights:
        """Construct validated FusionWeights from a flat or nested `tsr_edge_model.json` payload."""
        if not isinstance(tsr_edge_model, Mapping):
            raise ValueError("tsr_edge_model_must_be_mapping")
        clf = tsr_edge_model.get("classifier")
        src = clf if isinstance(clf, Mapping) and "weights" in clf else tsr_edge_model
        raw_w = src.get("weights")
        if not isinstance(raw_w, Sequence) or isinstance(raw_w, (str, bytes)) or len(raw_w) != expected_dim:
            raise ValueError(f"tsr_edge_weights_dim_mismatch:expected_{expected_dim}")
        weights = tuple(float(v) for v in raw_w)
        if not all(math.isfinite(v) for v in weights):
            raise ValueError("tsr_edge_weights_non_finite")
        bias = float(src.get("bias", 0.0))
        if not math.isfinite(bias):
            raise ValueError("tsr_edge_bias_non_finite")
        gamma_cont = DEFAULT_GAMMA_CONT
        fusion_blk = tsr_edge_model.get("fusion")
        if isinstance(fusion_blk, Mapping):
            fw_map = fusion_blk.get("weights")
            if isinstance(fw_map, Mapping) and "gamma_cont" in fw_map:
                raw_g = float(fw_map["gamma_cont"])
                if not math.isfinite(raw_g):
                    raise ValueError("tsr_edge_gamma_cont_non_finite")
                gamma_cont = max(0.4, min(1.0, raw_g))
        return cls(gamma_cont=gamma_cont, edge_weights=weights, edge_bias=bias)


@dataclass(frozen=True)
class TilingResult:
    h_edges: tuple[tuple[int, ...], ...]
    v_edges: tuple[tuple[int, ...], ...]
    rectangles: tuple[tuple[int, int, int, int], ...]
    backend: str  # "highs" | "dcel_fallback"
    degraded_grid: bool
    time_ms: float
    time_limit_s: float
    threads: int
    objective: float
    vertex_constraints: int
    mccormick_constraints: int


def _slices_too_many_tokens(
    pos: float,
    axis_kind: str,
    tokens: Sequence[Any],
    reject_ratio: float = TOKEN_SLICE_REJECT_RATIO,
) -> bool:
    if not tokens:
        return False
    crossing = sliced = 0
    for t in tokens:
        x0, y0, x1, y1 = _tok_box(t)
        lo, hi = (x0, x1) if axis_kind == "x" else (y0, y1)
        span = hi - lo
        if span > 0 and lo <= pos <= hi:
            crossing += 1
            if (lo + 0.2 * span) <= pos <= (lo + 0.8 * span):
                sliced += 1
    return crossing > 0 and (sliced / crossing) > reject_ratio


def _has_protected_narrow_column(a: float, b: float, tokens: Sequence[Any], n_rows: int) -> bool:
    lo, hi = (a, b) if a <= b else (b, a)
    if hi - lo < NARROW_COL_MIN_PX:
        return False
    threshold = max(2, math.floor(NARROW_COL_MIN_FRACTION * max(1, n_rows)))
    count = 0
    for t in tokens:
        x0, _, x1, _ = _tok_box(t)
        if lo < 0.5 * (x0 + x1) < hi:
            count += 1
            if count >= threshold:
                return True
    return False


def fuse_axes(
    vec_axes: Sequence[float],
    cv_axes: Sequence[float],
    tsr_axes: Sequence[float],
    ws_axes: Sequence[float],
    *,
    axis_kind: str,
    tokens: Sequence[Any] = (),
    dpi: int = 300,
    n_rows: int = 1,
) -> list[float]:
    """Merge axes in strict priority `vec(1.5pt) -> cv(3px) -> tsr(6px) -> ws(8px)`."""
    min_spacing_px = AXIS_MIN_SPACING_PT * (dpi / 72.0)
    tiers = (
        ("vec", vec_axes, 1.5 * (dpi / 72.0)),
        ("cv", cv_axes, 3.0),
        ("tsr", tsr_axes, 6.0),
        ("ws", ws_axes, 8.0),
    )
    accepted: list[float] = []
    for name, candidates, tol in tiers:
        for raw in sorted(float(v) for v in candidates):
            if name in ("tsr", "ws") and _slices_too_many_tokens(raw, axis_kind, tokens):
                continue
            if not accepted:
                accepted.append(raw)
                continue
            nearest = min(accepted, key=lambda a: abs(a - raw))
            dist = abs(raw - nearest)
            if dist <= tol or dist < min_spacing_px:
                if axis_kind == "x" and _has_protected_narrow_column(nearest, raw, tokens, n_rows):
                    accepted.append(raw)
                continue
            accepted.append(raw)
    accepted.sort()
    out: list[float] = []
    for v in accepted:
        if not out or (v - out[-1]) >= min_spacing_px - 1e-6:
            out.append(v)
    return out


def _edge_token_cut_fraction(orient: str, pos: float, lo: float, hi: float, tokens: Sequence[Any]) -> float:
    span = max(1.0, hi - lo)
    overlap = 0.0
    for t in tokens:
        x0, y0, x1, y1 = _tok_box(t)
        if orient == "H":
            h = y1 - y0
            if (y0 + 0.15 * h) <= pos <= (y1 - 0.15 * h):
                overlap += max(0.0, min(x1, hi) - max(x0, lo))
        else:
            w = x1 - x0
            if (x0 + 0.15 * w) <= pos <= (x1 - 0.15 * w):
                overlap += max(0.0, min(y1, hi) - max(y0, lo))
    return min(1.0, overlap / span)


def _lookup(grid: Sequence[Sequence[float]] | None, r: int, c: int) -> float:
    if not grid or r < 0 or r >= len(grid) or not grid[r] or c < 0 or c >= len(grid[r]):
        return 0.0
    return float(grid[r][c])


_DEFAULT_FUSION_WEIGHTS = FusionWeights()


def score_grid_edges(
    x_axes: Sequence[float],
    y_axes: Sequence[float],
    *,
    vec_h_probs: Sequence[Sequence[float]] | None = None,
    vec_v_probs: Sequence[Sequence[float]] | None = None,
    vec_observed: bool = False,
    cv_h_probs: Sequence[Sequence[float]] | None = None,
    cv_v_probs: Sequence[Sequence[float]] | None = None,
    tsr_h_probs: Sequence[Sequence[float]] | None = None,
    tsr_v_probs: Sequence[Sequence[float]] | None = None,
    ws_h_probs: Sequence[Sequence[float]] | None = None,
    ws_v_probs: Sequence[Sequence[float]] | None = None,
    tokens: Sequence[Any] = (),
    weights: FusionWeights = _DEFAULT_FUSION_WEIGHTS,
) -> tuple[list[list[float]], list[list[float]]]:
    """Compute log-odds edge weights for internal H (`R-1 x C`) and V (`R x C-1`) edges."""
    n_rows, n_cols = len(y_axes) - 1, len(x_axes) - 1
    beta = max(6.0, min(8.0, weights.beta_tok))
    has_cv = bool(cv_h_probs or cv_v_probs)
    has_tsr = bool(tsr_h_probs or tsr_v_probs)
    has_ws = bool(ws_h_probs or ws_v_probs)

    def _score(orient: str, pos: float, lo: float, hi: float, pv: float, pc: float, pt: float, pw: float) -> float:
        tok_cut = _edge_token_cut_fraction(orient, pos, lo, hi, tokens)
        if weights.edge_weights is not None and len(weights.edge_weights) == 14:
            cont = max(pv if vec_observed else 0.0, pc)
            feats = extract_edge_features(
                {
                    "p_vec": pv,
                    "vec_observed": vec_observed,
                    "p_cv": pc,
                    "p_tsr": pt,
                    "p_ws": pw,
                    "ink_density": pc,
                    "continuity_ratio": cont,
                    "token_cut_ratio": tok_cut,
                    "gap_ratio": max(0.0, 1.0 - cont),
                }
            )
            return (
                weights.edge_bias
                + sum(w * f for w, f in zip(weights.edge_weights, feats, strict=False))
                - beta * tok_cut
            )
        cv_only = has_cv and not vec_observed and not has_tsr and not has_ws
        w_sum = -0.35 if cv_only else weights.bias
        if vec_observed:
            w_sum += weights.w_vec * (pv - 0.35)
        if has_cv:
            w_sum += weights.w_cv * (pc - 0.35)
        if has_tsr:
            w_sum += weights.w_tsr * (pt - 0.35)
        if has_ws:
            w_sum += weights.w_ws * (pw - 0.35)
        tok_pen = min(beta * tok_cut, 0.45) if (cv_only and pc >= 0.93) else (beta * tok_cut)
        return w_sum - tok_pen

    h_scores = [
        [
            _score(
                "H",
                y_axes[r],
                x_axes[c],
                x_axes[c + 1],
                _lookup(vec_h_probs, r, c),
                _lookup(cv_h_probs, r, c),
                _lookup(tsr_h_probs, r, c),
                _lookup(ws_h_probs, r, c),
            )
            for c in range(n_cols)
        ]
        for r in range(1, n_rows)
    ]
    v_scores = [
        [
            _score(
                "V",
                x_axes[c],
                y_axes[r],
                y_axes[r + 1],
                _lookup(vec_v_probs, r, c),
                _lookup(cv_v_probs, r, c),
                _lookup(tsr_v_probs, r, c),
                _lookup(ws_v_probs, r, c),
            )
            for c in range(1, n_cols)
        ]
        for r in range(n_rows)
    ]
    return h_scores, v_scores


def solve_rectangular_tiling(
    h_scores: Sequence[Sequence[float]],
    v_scores: Sequence[Sequence[float]],
    *,
    gamma_cont: float = DEFAULT_GAMMA_CONT,
    time_limit_s: float = DEFAULT_TIME_LIMIT_S,
    highspy_module: Any | None = None,
    force_timeout: bool = False,
) -> TilingResult:
    """Solve global rectangular tiling via `HiGHS MILP` (1 thread, 1.5s cap) with DCEL fallback."""
    t0 = time.perf_counter()
    gamma = max(0.4, min(1.0, gamma_cont))
    n_rows = len(v_scores) if v_scores else len(h_scores) + 1
    n_cols = len(h_scores[0]) if h_scores and h_scores[0] else (len(v_scores[0]) + 1 if v_scores and v_scores[0] else 1)
    vc_exp = 8 * max(0, n_rows - 1) * max(0, n_cols - 1)
    mc_exp = 6 * max(0, n_rows - 1) * max(0, n_cols - 1)

    mod = highspy_module
    if mod is None and not force_timeout:
        try:
            import highspy

            mod = highspy
        except Exception:
            mod = None

    highs_failed = False
    if mod is not None and not force_timeout:
        res = _solve_highs_milp(mod, h_scores, v_scores, gamma_cont=gamma, time_limit_s=time_limit_s)
        if res is not None:
            h_int, v_int, obj, vc, mc = res
            fh, fv = _full_edges(h_int, v_int, n_cols)
            return TilingResult(
                tuple(tuple(r) for r in fh),
                tuple(tuple(r) for r in fv),
                tuple(extract_rectangles_from_edges(fh, fv)),
                "highs",
                False,
                (time.perf_counter() - t0) * 1000.0,
                time_limit_s,
                1,
                obj,
                vc,
                mc,
            )
        highs_failed = True

    h_int, v_int, obj, amb_repairs = _solve_dcel_fallback(h_scores, v_scores, gamma_cont=gamma)
    fh, fv = _full_edges(h_int, v_int, n_cols)
    rects = extract_rectangles_from_edges(fh, fv)
    is_degraded = bool(force_timeout or highs_failed or amb_repairs > 0 or not rects)
    return TilingResult(
        tuple(tuple(r) for r in fh),
        tuple(tuple(r) for r in fv),
        tuple(rects),
        "dcel_fallback",
        is_degraded,
        (time.perf_counter() - t0) * 1000.0,
        time_limit_s,
        1,
        obj,
        vc_exp,
        mc_exp,
    )


__all__ = [
    "AXIS_MIN_SPACING_PT",
    "DEFAULT_GAMMA_CONT",
    "DEFAULT_TIME_LIMIT_S",
    "NARROW_COL_MIN_FRACTION",
    "NARROW_COL_MIN_PX",
    "TOKEN_SLICE_REJECT_RATIO",
    "FusionWeights",
    "TilingResult",
    "_full_edges",
    "_rect_to_edges",
    "_solve_dcel_fallback",
    "_solve_highs_milp",
    "_tiling_objective",
    "extract_rectangles_from_edges",
    "fuse_axes",
    "score_grid_edges",
    "solve_rectangular_tiling",
]
