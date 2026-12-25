"""Borderless TSR: Docstrum spacing, XY-Cut++ banner pre-masking, Breuel rivers, MAD test, wrap merge."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

BANNER_WIDTH_RATIO = 0.60
RIVER_MIN_FACTOR = 1.8
MAD_MAX_FACTOR = 0.4
WRAP_DY_FACTOR = 1.25


@dataclass(frozen=True)
class BorderlessGridResult:
    status: str  # "ok" | "skipped" | "rejected"
    x_axes: tuple[float, ...]
    y_axes: tuple[float, ...]
    h_probs: tuple[tuple[float, ...], ...]
    v_probs: tuple[tuple[float, ...], ...]
    rivers: tuple[tuple[float, float], ...]
    banner_rows: tuple[int, ...]
    h_med: float
    s_word: float
    dy_line: float
    mad: float
    passed_alignment_test: bool


def _tok_box(tok: Any) -> tuple[float, float, float, float]:
    b = tok.box if hasattr(tok, "box") else tok[1]
    return float(b[0]), float(b[1]), float(b[2]), float(b[3])


def _median(vals: Sequence[float], default: float = 0.0) -> float:
    if not vals:
        return default
    s = sorted(vals)
    m = len(s) // 2
    return s[m] if len(s) % 2 else 0.5 * (s[m - 1] + s[m])


def _mad(vals: Sequence[float]) -> float:
    if len(vals) < 2:
        return 0.0
    med = _median(vals)
    return _median([abs(v - med) for v in vals])


def _group_lines(tokens: Sequence[Any], h_med: float) -> list[list[Any]]:
    ordered = sorted(tokens, key=lambda t: (0.5 * (_tok_box(t)[1] + _tok_box(t)[3]), _tok_box(t)[0]))
    lines: list[list[Any]] = []
    for tok in ordered:
        _, y0, _, y1 = _tok_box(tok)
        cy = 0.5 * (y0 + y1)
        if lines:
            ref = _tok_box(lines[-1][0])
            rcy = 0.5 * (ref[1] + ref[3])
            if abs(cy - rcy) <= max(0.55 * h_med, 3.0):
                lines[-1].append(tok)
                continue
        lines.append([tok])
    for line in lines:
        line.sort(key=lambda t: _tok_box(t)[0])
    return lines


def _compute_word_gap(lines: Sequence[Sequence[Any]]) -> float:
    gaps: list[float] = []
    for line in lines:
        for a, b in zip(line, line[1:]):
            gap = _tok_box(b)[0] - _tok_box(a)[2]
            if 0.5 <= gap <= 80.0:
                gaps.append(gap)
    if not gaps:
        return 8.0
    # Use lower quartile / small intra-line gaps as s_word to stay robust against wide column gutters.
    gaps.sort()
    k = max(0, len(gaps) // 4)
    return gaps[k]


def _is_banner_line(line: Sequence[Any], table_width: float, s_word: float) -> bool:
    if len(line) < 2:
        b = _tok_box(line[0])
        return (b[2] - b[0]) > BANNER_WIDTH_RATIO * table_width
    span = _tok_box(line[-1])[2] - _tok_box(line[0])[0]
    if span <= BANNER_WIDTH_RATIO * table_width:
        return False
    # A banner/header line flows continuously without wide column gutters.
    max_gap = max(_tok_box(b)[0] - _tok_box(a)[2] for a, b in zip(line, line[1:]))
    return max_gap <= max(2.2 * s_word, 0.08 * table_width)


def _find_breuel_rivers(
    lines: Sequence[Sequence[Any]],
    x_min: float,
    x_max: float,
    min_river_width: float,
) -> list[tuple[float, float]]:
    if not lines or x_max <= x_min:
        return []
    intervals: list[tuple[float, float]] = []
    for line in lines:
        for tok in line:
            bx0, _, bx1, _ = _tok_box(tok)
            intervals.append((bx0, bx1))
    intervals.sort()
    merged: list[list[float]] = [[intervals[0][0], intervals[0][1]]]
    for lo, hi in intervals[1:]:
        if lo <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], hi)
        else:
            merged.append([lo, hi])
    rivers: list[tuple[float, float]] = []
    for (_, a_hi), (b_lo, _) in zip(merged, merged[1:]):
        if b_lo - a_hi >= min_river_width:
            rivers.append((a_hi, b_lo))
    return rivers


def _column_alignment_mad(lines: Sequence[Sequence[Any]], x_axes: Sequence[float]) -> float:
    mads: list[float] = []
    for col_lo, col_hi in zip(x_axes, x_axes[1:]):
        lefts: list[float] = []
        centers: list[float] = []
        rights: list[float] = []
        for line in lines:
            toks = [t for t in line if col_lo <= 0.5 * (_tok_box(t)[0] + _tok_box(t)[2]) < col_hi]
            if not toks:
                continue
            x0 = _tok_box(toks[0])[0]
            x1 = _tok_box(toks[-1])[2]
            lefts.append(x0)
            centers.append(0.5 * (x0 + x1))
            rights.append(x1)
        if len(lefts) >= 2:
            mads.append(min(_mad(lefts), _mad(centers), _mad(rights)))
    return _median(mads, default=0.0)


def _merge_wrapped_lines(
    lines: Sequence[Sequence[Any]],
    banner_flags: Sequence[bool],
    x_axes: Sequence[float],
    dy_line: float,
) -> tuple[list[list[Any]], list[bool]]:
    if len(lines) < 2 or len(x_axes) < 3:
        return [list(ln) for ln in lines], list(banner_flags)
    out_lines: list[list[Any]] = [list(lines[0])]
    out_banners: list[bool] = [banner_flags[0]]
    col0_hi = x_axes[1]
    for line, is_ban in zip(lines[1:], banner_flags[1:]):
        if is_ban or out_banners[-1]:
            out_lines.append(list(line))
            out_banners.append(is_ban)
            continue
        prev_y1 = max(_tok_box(t)[3] for t in out_lines[-1])
        cur_y0 = min(_tok_box(t)[1] for t in line)
        gap_y = cur_y0 - prev_y1
        has_lead = any(0.5 * (_tok_box(t)[0] + _tok_box(t)[2]) < col0_hi for t in line)
        # Merge continuation line when vertical spacing <= 1.25 * dy_line and leading column is empty.
        if not has_lead and gap_y <= WRAP_DY_FACTOR * max(dy_line, 1.0):
            out_lines[-1].extend(line)
        else:
            out_lines.append(list(line))
            out_banners.append(is_ban)
    return out_lines, out_banners


def detect_borderless_grid(
    tokens: Sequence[Any],
    region_box: Sequence[float] | None = None,
) -> BorderlessGridResult:
    """Detect borderless table structure using Docstrum, banner pre-masking, Breuel rivers & 3-mode MAD."""
    if len(tokens) < 4:
        return BorderlessGridResult("skipped", (), (), (), (), (), (), 0.0, 0.0, 0.0, 0.0, False)

    boxes = [_tok_box(t) for t in tokens]
    if region_box is not None and len(region_box) == 4:
        x_min, y_min, x_max, y_max = (float(v) for v in region_box)
    else:
        x_min = min(b[0] for b in boxes)
        y_min = min(b[1] for b in boxes)
        x_max = max(b[2] for b in boxes)
        y_max = max(b[3] for b in boxes)
    table_w = max(1.0, x_max - x_min)
    h_med = _median([b[3] - b[1] for b in boxes if b[3] > b[1]], default=12.0)

    lines = _group_lines(tokens, h_med)
    if len(lines) < 2:
        return BorderlessGridResult("skipped", (), (), (), (), (), (), h_med, 0.0, h_med, 0.0, False)

    s_word = _compute_word_gap(lines)
    ys_center = [_median([0.5 * (_tok_box(t)[1] + _tok_box(t)[3]) for t in ln]) for ln in lines]
    dy_line = _median([b - a for a, b in zip(ys_center, ys_center[1:]) if b > a], default=h_med * 1.4)

    banner_flags = [_is_banner_line(ln, table_w, s_word) for ln in lines]
    body_lines = [ln for ln, is_ban in zip(lines, banner_flags) if not is_ban]
    if len(body_lines) < 2:
        body_lines = list(lines)
        banner_flags = [False] * len(lines)

    min_river_w = max(4.0, RIVER_MIN_FACTOR * s_word)
    rivers = _find_breuel_rivers(body_lines, x_min, x_max, min_river_w)
    if not rivers:
        return BorderlessGridResult("rejected", (), (), (), (), (), (), h_med, s_word, dy_line, 999.0, False)

    x_axes = [x_min, *(0.5 * (a + b) for a, b in rivers), x_max]
    mad_val = _column_alignment_mad(body_lines, x_axes)
    passed_mad = mad_val <= MAD_MAX_FACTOR * max(h_med, 1.0)
    if not passed_mad:
        return BorderlessGridResult(
            "rejected", tuple(x_axes), (), (), (), tuple(rivers), (), h_med, s_word, dy_line, mad_val, False
        )

    merged_lines, merged_banners = _merge_wrapped_lines(lines, banner_flags, x_axes, dy_line)
    y_axes: list[float] = [min(y_min, min(_tok_box(t)[1] for t in merged_lines[0]) - 2.0)]
    for prev_ln, cur_ln in zip(merged_lines, merged_lines[1:]):
        y_axes.append(0.5 * (max(_tok_box(t)[3] for t in prev_ln) + min(_tok_box(t)[1] for t in cur_ln)))
    y_axes.append(max(y_max, max(_tok_box(t)[3] for t in merged_lines[-1]) + 2.0))

    n_rows = len(merged_lines)
    n_cols = len(x_axes) - 1
    banner_rows = tuple(r for r, flag in enumerate(merged_banners) if flag)
    h_probs = tuple(tuple(0.78 for _ in range(n_cols)) for _ in range(n_rows + 1))
    v_probs: list[tuple[float, ...]] = []
    for r, is_ban in enumerate(merged_banners):
        if is_ban:
            # Banner rows suppress internal vertical dividers so they span cleanly across columns.
            v_probs.append(tuple([0.85] + [0.05] * max(0, n_cols - 1) + [0.85]))
        else:
            v_probs.append(tuple([0.85] + [0.76] * max(0, n_cols - 1) + [0.85]))

    return BorderlessGridResult(
        status="ok",
        x_axes=tuple(x_axes),
        y_axes=tuple(y_axes),
        h_probs=h_probs,
        v_probs=tuple(v_probs),
        rivers=tuple(rivers),
        banner_rows=banner_rows,
        h_med=h_med,
        s_word=s_word,
        dy_line=dy_line,
        mad=mad_val,
        passed_alignment_test=True,
    )
