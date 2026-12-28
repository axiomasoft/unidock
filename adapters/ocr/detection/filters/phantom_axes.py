"""Phantom interior axis pruning and double-rule separator collapsing (fixes JOURNAL-001 p3 r14)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from adapters.common.bbox import tok_box as _tok_box
from adapters.common.bbox import tok_text as _tok_text
from adapters.common.bbox import token_cut_ratio as _tok_cut_ratio
from adapters.ocr.detection.config import PhantomAxisPolicy

_DEFAULT_PHANTOM_AXIS_POLICY = PhantomAxisPolicy()


def merge_prob_rows(probs: Sequence[Sequence[float]], keep_idx: Sequence[int], *, is_h: bool) -> list[list[float]]:
    if not probs:
        return []
    if is_h:
        return [list(probs[r]) for r in keep_idx if r < len(probs)]
    return [
        [
            max((float(probs[r][c]) for r in range(r0, r1) if r < len(probs) and c < len(probs[r])), default=0.0)
            for c in range(len(probs[0]))
        ]
        for r0, r1 in zip(keep_idx, keep_idx[1:], strict=False)
    ]


def merge_prob_cols(probs: Sequence[Sequence[float]], keep_idx: Sequence[int], *, is_h: bool) -> list[list[float]]:
    if not probs:
        return []
    if not is_h:
        return [[float(row[c]) for c in keep_idx if c < len(row)] for row in probs]
    return [
        [
            max((float(row[c]) for c in range(c0, c1) if c < len(row)), default=0.0)
            for c0, c1 in zip(keep_idx, keep_idx[1:], strict=False)
        ]
        for row in probs
    ]


def prune_phantom_axes(
    xs: list[int],
    ys: list[int],
    h_probs: list[list[float]],
    v_probs: list[list[float]],
    tokens: Sequence[Any],
    *,
    policy: PhantomAxisPolicy = _DEFAULT_PHANTOM_AXIS_POLICY,
) -> tuple[list[int], list[int], list[list[float]], list[list[float]]]:
    """Drop phantom intra-row/intra-col axes while preserving short header-only dividers."""
    if len(ys) > 3 and h_probs:
        row_hs = sorted(ys[i + 1] - ys[i] for i in range(len(ys) - 1) if ys[i + 1] > ys[i])
        med_h = row_hs[len(row_hs) // 2] if row_hs else 20.0
        n_cols = max(1, len(xs) - 1)
        keep_y = [0]
        for r in range(1, len(ys) - 1):
            row_p = h_probs[r] if r < len(h_probs) else ()
            max_hp = max((float(v) for v in row_p), default=0.0)
            avg_hp = (sum(float(v) for v in row_p) / max(1, len(row_p))) if row_p else 0.0
            if max_hp < policy.h_drop_max_prob:
                continue
            cut = _tok_cut_ratio("H", float(ys[r]), float(xs[0]), float(xs[-1]), tokens)
            strong_h_cut = sum(1 for v in row_p if float(v) >= policy.h_cut_max_prob)
            if cut > policy.h_cut_ratio_max and (
                (max_hp < policy.h_cut_max_prob and avg_hp < policy.h_cut_avg_prob)
                or strong_h_cut < max(2, int(policy.h_cut_strong_frac * n_cols))
            ):
                continue
            # Body-row weak horizontal splitter (fixes narrow continuation sub-bands cutting text).
            if len(ys) >= 6 and r >= 2 and avg_hp < policy.body_h_avg_max:
                strong_h_cols = sum(1 for v in row_p if float(v) >= policy.body_h_strong_thresh)
                sub_band = min(ys[r] - ys[r - 1], ys[r + 1] - ys[r])
                if strong_h_cols < max(2, int(policy.body_h_strong_frac * n_cols)) and (
                    sub_band < policy.body_sub_band_frac * med_h or cut > policy.body_sub_cut_max
                ):
                    continue
            keep_y.append(r)
        keep_y.append(len(ys) - 1)
        if 2 <= len(keep_y) < len(ys):
            ys = [ys[i] for i in keep_y]
            h_probs = merge_prob_rows(h_probs, keep_y, is_h=True)
            v_probs = merge_prob_rows(v_probs, keep_y, is_h=False)

    if len(xs) > 3 and v_probs:
        n_rows = len(v_probs)
        header_rows = min(policy.v_hdr_rows, n_rows)
        keep_x = [0]
        for c in range(1, len(xs) - 1):
            col_vals = [float(v_probs[r][c]) for r in range(n_rows) if c < len(v_probs[r])]
            mean_vp = (sum(col_vals) / max(1, len(col_vals))) if col_vals else 0.0
            hdr_strong = any(
                float(v_probs[r][c]) >= policy.v_hdr_strong_min for r in range(header_rows) if c < len(v_probs[r])
            )
            if mean_vp < policy.v_drop_mean_min and not hdr_strong:
                continue
            keep_x.append(c)
        keep_x.append(len(xs) - 1)
        if 2 <= len(keep_x) < len(xs):
            xs = [xs[i] for i in keep_x]
            h_probs = merge_prob_cols(h_probs, keep_x, is_h=True)
            v_probs = merge_prob_cols(v_probs, keep_x, is_h=False)
    return xs, ys, h_probs, v_probs


def collapse_double_rule_rows(
    xs: list[int],
    ys: list[int],
    h_probs: list[list[float]],
    v_probs: list[list[float]],
    tokens: Sequence[Any] = (),
) -> tuple[list[int], list[int], list[list[float]], list[list[float]]]:
    """Collapse thin empty separator strips between double horizontal rules."""
    if len(ys) < 4 or not h_probs or not v_probs:
        return xs, ys, h_probs, v_probs
    row_hs = sorted(ys[r + 1] - ys[r] for r in range(len(ys) - 1) if ys[r + 1] > ys[r])
    med_h = row_hs[len(row_hs) // 2] if row_hs else 20
    if med_h < 24:
        return xs, ys, h_probs, v_probs
    max_strip_h = max(24, int(0.42 * med_h))
    drop: set[int] = set()
    for r in range(len(ys) - 1):
        if ys[r + 1] - ys[r] > max_strip_h:
            continue
        top_h = max((float(v) for v in (h_probs[r] if r < len(h_probs) else ())), default=0.0)
        bot_h = max((float(v) for v in (h_probs[r + 1] if (r + 1) < len(h_probs) else ())), default=0.0)
        if top_h < 0.65 or bot_h < 0.65:
            continue
        has_tok = any(
            xs[0] <= 0.5 * (_tok_box(t)[0] + _tok_box(t)[2]) <= xs[-1]
            and ys[r] <= 0.5 * (_tok_box(t)[1] + _tok_box(t)[3]) <= ys[r + 1]
            and any(ch.isalnum() for ch in _tok_text(t))
            for t in tokens
        )
        rem = r + 1 if r == 0 else r
        if not has_tok and 0 < rem < len(ys) - 1:
            drop.add(rem)
    if not drop:
        return xs, ys, h_probs, v_probs
    keep_y = [i for i in range(len(ys)) if i not in drop]
    if len(keep_y) < 2 or len(keep_y) == len(ys):
        return xs, ys, h_probs, v_probs
    return (
        xs,
        [ys[i] for i in keep_y],
        merge_prob_rows(h_probs, keep_y, is_h=True),
        merge_prob_rows(v_probs, keep_y, is_h=False),
    )


__all__ = ["collapse_double_rule_rows", "merge_prob_cols", "merge_prob_rows", "prune_phantom_axes"]
