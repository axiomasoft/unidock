"""Outer edge trimming preserving enclosed narrow columns and peeling signature rows (iter7 fix #1)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from adapters.common.bbox import tok_box as _tok_box
from adapters.common.bbox import tok_text as _tok_text
from adapters.ocr.detection.config import EdgeTrimPolicy

_DEFAULT_EDGE_TRIM_POLICY = EdgeTrimPolicy()


def _col_has_tok(xs: Sequence[int], ys: Sequence[int], c_idx: int, tokens: Sequence[Any]) -> bool:
    if not tokens:
        return False
    x0, x1, y0, y1 = xs[c_idx], xs[c_idx + 1], ys[0], ys[-1]
    for t in tokens:
        bx0, by0, bx1, by1 = _tok_box(t)
        if x0 <= 0.5 * (bx0 + bx1) <= x1 and y0 <= 0.5 * (by0 + by1) <= y1 and any(ch.isalnum() for ch in _tok_text(t)):
            return True
    return False


def _is_enclosed_outer_col(
    h_probs: Sequence[Sequence[float]],
    v_probs: Sequence[Sequence[float]],
    *,
    col_idx: int,
    outer_v_idx: int,
    inner_v_idx: int,
    policy: EdgeTrimPolicy,
) -> bool:
    """True when a narrow outer column (e.g. '№') is walled on both sides with >=2 strong H rules."""
    if not v_probs:
        return False
    ov = [float(r[outer_v_idx]) for r in v_probs if outer_v_idx < len(r)]
    iv = [float(r[inner_v_idx]) for r in v_probs if inner_v_idx < len(r)]
    if not ov or not iv:
        return False
    if (sum(ov) / len(ov)) < policy.enclosed_v_mean_min or (sum(iv) / len(iv)) < policy.enclosed_v_mean_min:
        return False
    strong_h = sum(1 for r in h_probs if col_idx < len(r) and float(r[col_idx]) >= policy.enclosed_h_strong_thresh)
    return strong_h >= policy.enclosed_h_strong_min_count


def _should_peel_col(
    xs: Sequence[int],
    ys: Sequence[int],
    h_probs: Sequence[Sequence[float]],
    v_probs: Sequence[Sequence[float]],
    tokens: Sequence[Any],
    *,
    is_left: bool,
    policy: EdgeTrimPolicy,
) -> bool:
    c_idx = 0 if is_left else len(xs) - 2
    col_hp = [float(h_probs[r][c_idx]) for r in range(len(h_probs)) if c_idx < len(h_probs[r])]
    avg_h = (sum(col_hp) / max(1, len(col_hp))) if col_hp else 0.0
    max_h = max(col_hp, default=0.0)
    if avg_h >= policy.col_min_h_avg and not (
        tokens
        and not _col_has_tok(xs, ys, c_idx, tokens)
        and avg_h < policy.col_empty_h_avg
        and max_h < policy.col_empty_h_max
    ):
        return False
    # Never peel geometrically enclosed outer columns (e.g. narrow '№' column with strong walls).
    outer_v = 0 if is_left else len(xs) - 1
    inner_v = 1 if is_left else len(xs) - 2
    return not _is_enclosed_outer_col(
        h_probs, v_probs, col_idx=c_idx, outer_v_idx=outer_v, inner_v_idx=inner_v, policy=policy
    )


def _is_weak_or_signature_row(row_vp: Sequence[float], policy: EdgeTrimPolicy) -> bool:
    strong_v = sum(1 for v in row_vp if float(v) >= policy.row_v_strong_thresh)
    if strong_v < policy.row_min_strong_v:
        return True
    if (
        len(row_vp) >= policy.sig_row_min_cols
        and float(row_vp[0]) < policy.sig_row_outer_v_max
        and float(row_vp[-1]) < policy.sig_row_outer_v_max
    ):
        return strong_v < max(3, int(policy.sig_row_strong_frac * len(row_vp)))
    return False


def trim_table_edges(
    xs: list[int],
    ys: list[int],
    h_probs: list[list[float]],
    v_probs: list[list[float]],
    tokens: Sequence[Any] = (),
    *,
    policy: EdgeTrimPolicy = _DEFAULT_EDGE_TRIM_POLICY,
) -> tuple[list[int], list[int], list[list[float]], list[list[float]]]:
    """Trim unenclosed outer columns and weak/signature outer rows."""
    while len(xs) > 2 and h_probs:
        if _should_peel_col(xs, ys, h_probs, v_probs, tokens, is_left=True, policy=policy):
            xs = xs[1:]
            h_probs = [list(row[1:]) for row in h_probs]
            v_probs = [list(row[1:]) for row in v_probs]
            continue
        if _should_peel_col(xs, ys, h_probs, v_probs, tokens, is_left=False, policy=policy):
            xs = xs[:-1]
            h_probs = [list(row[:-1]) for row in h_probs]
            v_probs = [list(row[:-1]) for row in v_probs]
            continue
        break
    while len(ys) > 2 and v_probs:
        if _is_weak_or_signature_row(v_probs[0], policy):
            ys, h_probs, v_probs = ys[1:], h_probs[1:], v_probs[1:]
            continue
        if _is_weak_or_signature_row(v_probs[-1], policy):
            ys, h_probs, v_probs = ys[:-1], h_probs[:-1], v_probs[:-1]
            continue
        break
    return xs, ys, h_probs, v_probs


__all__ = ["trim_table_edges"]
