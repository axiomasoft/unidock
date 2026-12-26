"""Geometric CAD floor-plan filter, phantom axis pruning, and stacked-table white-gap splitting."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any


def _tok_box(tok: Any) -> tuple[float, float, float, float]:
    b = tok.box if hasattr(tok, "box") else tok[1]
    return float(b[0]), float(b[1]), float(b[2]), float(b[3])


def _tok_text(tok: Any) -> str:
    return str(tok.text if hasattr(tok, "text") else tok[2])


def _tok_cut_ratio(orient: str, pos: float, lo: float, hi: float, tokens: Sequence[Any]) -> float:
    span = max(1.0, hi - lo)
    cut = 0.0
    for tok in tokens:
        x0, y0, x1, y1 = _tok_box(tok)
        if orient == "H":
            if y0 + 0.15 * (y1 - y0) <= pos <= y1 - 0.15 * (y1 - y0):
                ov = min(x1, hi) - max(x0, lo)
                if ov > 0:
                    cut += ov
        else:
            if x0 + 0.15 * (x1 - x0) <= pos <= x1 - 0.15 * (x1 - x0):
                ov = min(y1, hi) - max(y0, lo)
                if ov > 0:
                    cut += ov
    return min(1.0, cut / span)


def is_cad_drawing_region(
    lines_bin: Any,
    xs: Sequence[int],
    ys: Sequence[int],
    rects: Sequence[tuple[int, int, int, int]],
    tokens: Sequence[Any],
) -> bool:
    """Reject CAD floor-plans/diagrams masquerading as multi-cell tables (purely geometric)."""
    n_cols = len(xs) - 1
    if len(rects) < 8 or n_cols < 6:
        return False
    tx0, ty0, tx1, ty1 = int(xs[0]), int(ys[0]), int(xs[-1]), int(ys[-1])
    t_area = max(1.0, float((tx1 - tx0) * (ty1 - ty0)))

    def _is_clean_word(t: Any) -> bool:
        bx0, by0, bx1, by1 = _tok_box(t)
        if max(0.0, bx1 - bx0) * max(0.0, by1 - by0) > 0.25 * t_area:
            return False
        txt = _tok_text(t).strip()
        alnum = sum(1 for ch in txt if ch.isalnum())
        return alnum >= 2 and (alnum / max(1, len(txt))) >= 0.65

    # Text-cell density and median cell text length.
    in_toks = [t for t in tokens if _tok_box(t)[2] > tx0 and _tok_box(t)[0] < tx1 and _tok_box(t)[3] > ty0 and _tok_box(t)[1] < ty1]
    clean_toks = [t for t in in_toks if _is_clean_word(t)]
    tok_area = sum(
        max(0.0, min(_tok_box(t)[2], tx1) - max(_tok_box(t)[0], tx0))
        * max(0.0, min(_tok_box(t)[3], ty1) - max(_tok_box(t)[1], ty0))
        for t in clean_toks
    )
    tok_density = tok_area / t_area
    cell_lens: list[int] = []
    alnum_garbage = 0
    for r0, r1, c0, c1 in rects:
        cx0, cy0, cx1, cy1 = xs[c0], ys[r0], xs[c1], ys[r1]
        joined = "".join(
            _tok_text(t).strip()
            for t in in_toks
            if cx0 <= 0.5 * (_tok_box(t)[0] + _tok_box(t)[2]) <= cx1
            and cy0 <= 0.5 * (_tok_box(t)[1] + _tok_box(t)[3]) <= cy1
        )
        if joined:
            cell_lens.append(len(joined))
            alnum_cnt = sum(1 for ch in joined if ch.isalnum())
            if alnum_cnt <= 3 or (alnum_cnt / len(joined)) < 0.70:
                alnum_garbage += 1
    pop_ratio = len(cell_lens) / max(1, len(rects))
    alnum_garbage_ratio = alnum_garbage / max(1, len(cell_lens))
    low_text = (
        (tok_density < 0.035)
        or (pop_ratio < 0.35)
        or (pop_ratio < 0.48 and alnum_garbage_ratio >= 0.50)
    )
    if not low_text:
        return False
    if lines_bin is None:
        return False

    # Measure non-grid, non-text graphic ink inside table box (walls, doors, arcs, leaders).
    w, h = lines_bin.size
    x0 = max(0, min(w - 1, tx0))
    y0 = max(0, min(h - 1, ty0))
    x1 = max(x0 + 1, min(w, tx1))
    y1 = max(y0 + 1, min(h, ty1))
    sub = lines_bin.crop((x0, y0, x1, y1))
    # Stride sampling for fast O(10k) measurement on large pages.
    step = max(1, max(x1 - x0, y1 - y0) // 450)
    raw = sub.tobytes()
    sw = x1 - x0
    grid_x = {int(round(gx)) - x0 for gx in xs}
    grid_y = {int(round(gy)) - y0 for gy in ys}
    near_x = {xx for gx in grid_x for xx in range(gx - 3, gx + 4)}
    near_y = {yy for gy in grid_y for yy in range(gy - 3, gy + 4)}
    tok_boxes = [
        (int(_tok_box(t)[0]) - x0 - 3, int(_tok_box(t)[1]) - y0 - 3, int(_tok_box(t)[2]) - x0 + 3, int(_tok_box(t)[3]) - y0 + 3)
        for t in clean_toks
    ]

    non_grid_ink = 0
    non_grid_non_text = 0
    for yy in range(0, y1 - y0, step):
        in_gy = yy in near_y
        row = yy * sw
        for xx in range(0, sw, step):
            if raw[row + xx] >= 128:
                continue
            if in_gy or xx in near_x:
                continue
            non_grid_ink += 1
            if not any(bx0 <= xx <= bx1 and by0 <= yy <= by1 for bx0, by0, bx1, by1 in tok_boxes):
                non_grid_non_text += 1
    if non_grid_ink < 30:
        return False
    return (non_grid_non_text / non_grid_ink) > 0.55


def _merge_prob_rows(probs: Sequence[Sequence[float]], keep_idx: Sequence[int], *, is_h: bool) -> list[list[float]]:
    if not probs:
        return []
    if is_h:
        return [list(probs[r]) for r in keep_idx if r < len(probs)]
    out: list[list[float]] = []
    for r0, r1 in zip(keep_idx, keep_idx[1:]):
        out.append(
            [
                max((float(probs[r][c]) for r in range(r0, r1) if r < len(probs) and c < len(probs[r])), default=0.0)
                for c in range(len(probs[0]))
            ]
        )
    return out


def _merge_prob_cols(probs: Sequence[Sequence[float]], keep_idx: Sequence[int], *, is_h: bool) -> list[list[float]]:
    if not probs:
        return []
    if not is_h:
        return [[float(row[c]) for c in keep_idx if c < len(row)] for row in probs]
    out: list[list[float]] = []
    for row in probs:
        out.append([max((float(row[c]) for c in range(c0, c1) if c < len(row)), default=0.0) for c0, c1 in zip(keep_idx, keep_idx[1:])])
    return out


def prune_phantom_axes(
    xs: list[int],
    ys: list[int],
    h_probs: list[list[float]],
    v_probs: list[list[float]],
    tokens: Sequence[Any],
) -> tuple[list[int], list[int], list[list[float]], list[list[float]]]:
    """Drop phantom intra-row/intra-col axes while preserving short header-only vertical dividers."""
    if len(ys) > 3 and h_probs:
        keep_y = [0]
        for r in range(1, len(ys) - 1):
            row_p = h_probs[r] if r < len(h_probs) else ()
            max_hp = max((float(v) for v in row_p), default=0.0)
            avg_hp = (sum(float(v) for v in row_p) / max(1, len(row_p))) if row_p else 0.0
            if max_hp < 0.25:
                continue
            cut = _tok_cut_ratio("H", float(ys[r]), float(xs[0]), float(xs[-1]), tokens)
            if cut > 0.25 and max_hp < 0.65 and avg_hp < 0.45:
                continue
            keep_y.append(r)
        keep_y.append(len(ys) - 1)
        if len(keep_y) < len(ys) and len(keep_y) >= 2:
            ys = [ys[i] for i in keep_y]
            h_probs = _merge_prob_rows(h_probs, keep_y, is_h=True)
            v_probs = _merge_prob_rows(v_probs, keep_y, is_h=False)

    if len(xs) > 3 and v_probs:
        n_rows = len(v_probs)
        header_rows = min(5, n_rows)
        keep_x = [0]
        for c in range(1, len(xs) - 1):
            col_vals = [float(v_probs[r][c]) for r in range(n_rows) if c < len(v_probs[r])]
            mean_vp = (sum(col_vals) / max(1, len(col_vals))) if col_vals else 0.0
            hdr_strong = any(float(v_probs[r][c]) >= 0.70 for r in range(header_rows) if c < len(v_probs[r]))
            if mean_vp < 0.12 and not hdr_strong:
                continue
            keep_x.append(c)
        keep_x.append(len(xs) - 1)
        if len(keep_x) < len(xs) and len(keep_x) >= 2:
            xs = [xs[i] for i in keep_x]
            h_probs = _merge_prob_cols(h_probs, keep_x, is_h=True)
            v_probs = _merge_prob_cols(v_probs, keep_x, is_h=False)
    return xs, ys, h_probs, v_probs


def trim_table_edges(
    xs: list[int],
    ys: list[int],
    h_probs: list[list[float]],
    v_probs: list[list[float]],
    tokens: Sequence[Any] = (),
) -> tuple[list[int], list[int], list[list[float]], list[list[float]]]:
    """Trim empty outer columns missing horizontal rules and outer rows missing vertical rules."""
    def _col_has_tok(c_idx: int) -> bool:
        if not tokens:
            return False
        x0, x1 = xs[c_idx], xs[c_idx + 1]
        y0, y1 = ys[0], ys[-1]
        for t in tokens:
            bx0, by0, bx1, by1 = _tok_box(t)
            if x0 <= 0.5 * (bx0 + bx1) <= x1 and y0 <= 0.5 * (by0 + by1) <= y1 and any(ch.isalnum() for ch in _tok_text(t)):
                return True
        return False

    # Peel outer columns lacking horizontal rule coverage (or empty weak outer bands).
    while len(xs) > 2 and h_probs:
        c_last = len(xs) - 2
        left_hp = [float(h_probs[r][0]) for r in range(len(h_probs)) if h_probs[r]]
        l_avg = (sum(left_hp) / max(1, len(left_hp))) if left_hp else 0.0
        l_max = max(left_hp, default=0.0)
        if l_avg < 0.25 or (tokens and not _col_has_tok(0) and l_avg < 0.40 and l_max < 0.55):
            xs = xs[1:]
            h_probs = [list(row[1:]) for row in h_probs]
            v_probs = [list(row[1:]) for row in v_probs]
            continue
        right_hp = [float(h_probs[r][c_last]) for r in range(len(h_probs)) if c_last < len(h_probs[r])]
        r_avg = (sum(right_hp) / max(1, len(right_hp))) if right_hp else 0.0
        r_max = max(right_hp, default=0.0)
        if r_avg < 0.25 or (tokens and not _col_has_tok(c_last) and r_avg < 0.40 and r_max < 0.55):
            xs = xs[:-1]
            h_probs = [list(row[:-1]) for row in h_probs]
            v_probs = [list(row[:-1]) for row in v_probs]
            continue
        break

    # Peel outer rows where vertical rules have already terminated (scan folds / signature rules).
    while len(ys) > 2 and v_probs:
        top_strong = sum(1 for v in v_probs[0] if float(v) >= 0.60)
        if top_strong < 2:
            ys = ys[1:]
            h_probs = h_probs[1:]
            v_probs = v_probs[1:]
            continue
        bot_strong = sum(1 for v in v_probs[-1] if float(v) >= 0.60)
        if bot_strong < 2:
            ys = ys[:-1]
            h_probs = h_probs[:-1]
            v_probs = v_probs[:-1]
            continue
        break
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
        bh = ys[r + 1] - ys[r]
        if bh > max_strip_h:
            continue
        top_h = max((float(v) for v in (h_probs[r] if r < len(h_probs) else ())), default=0.0)
        bot_h = max((float(v) for v in (h_probs[r + 1] if (r + 1) < len(h_probs) else ())), default=0.0)
        if top_h < 0.65 or bot_h < 0.65:
            continue
        has_tok = False
        for t in tokens:
            bx0, by0, bx1, by1 = _tok_box(t)
            if xs[0] <= 0.5 * (bx0 + bx1) <= xs[-1] and ys[r] <= 0.5 * (by0 + by1) <= ys[r + 1]:
                if any(ch.isalnum() for ch in _tok_text(t)):
                    has_tok = True
                    break
        if has_tok:
            continue
        # Keep outer table bounds intact by dropping the inner redundant axis.
        rem = r + 1 if r == 0 else r
        if 0 < rem < len(ys) - 1:
            drop.add(rem)
    if not drop:
        return xs, ys, h_probs, v_probs
    keep_y = [i for i in range(len(ys)) if i not in drop]
    if len(keep_y) < 2 or len(keep_y) == len(ys):
        return xs, ys, h_probs, v_probs
    new_ys = [ys[i] for i in keep_y]
    new_hp = _merge_prob_rows(h_probs, keep_y, is_h=True)
    new_vp = _merge_prob_rows(v_probs, keep_y, is_h=False)
    return xs, new_ys, new_hp, new_vp


def split_stacked_tables(
    xs: list[int],
    ys: list[int],
    h_probs: list[list[float]],
    v_probs: list[list[float]],
    segments: Sequence[Any],
    tol: float,
    tokens: Sequence[Any] = (),
) -> list[tuple[list[int], list[int], list[list[float]], list[list[float]]]]:
    """Split stacked tables separated by horizontal white gaps or divider-free empty gutters."""
    if len(ys) < 5 or not v_probs:
        return [(xs, ys, h_probs, v_probs)]
    row_hs = sorted(ys[r + 1] - ys[r] for r in range(len(ys) - 1) if ys[r + 1] > ys[r])
    med_h = row_hs[len(row_hs) // 2] if row_hs else 20.0
    v_segs = [s for s in segments if s.orientation == "V" and xs[0] - tol <= s.x0 <= xs[-1] + tol]
    split_rows: list[int] = []
    for r in range(1, len(ys) - 2):
        row_vp = v_probs[r] if r < len(v_probs) else ()
        if not row_vp:
            continue
        band_h = ys[r + 1] - ys[r]
        if max(float(v) for v in row_vp) < 0.25:
            has_v_seg = any(s.y0 < ys[r + 1] - 4 and s.y1 > ys[r] + 4 for s in v_segs)
            if band_h >= 1.15 * med_h or not has_v_seg:
                split_rows.append(r)
                continue
        # Empty full-width gutter with zero interior vertical walls (stacked tables sharing outer frame).
        if (
            len(row_vp) >= 5
            and r >= 3
            and (len(ys) - 1 - (r + 1)) >= 3
            and max(float(v) for v in row_vp[1:-1]) < 0.20
            and band_h >= 0.75 * med_h
        ):
            n_v = len(row_vp)
            above_ratio = sum(1 for v in v_probs[r - 1] if float(v) >= 0.45) / n_v
            below_ratios = [
                sum(1 for v in v_probs[k] if float(v) >= 0.45) / n_v
                for k in (r + 1, r + 2)
                if k < len(v_probs)
            ]
            below_ratio = max(below_ratios, default=0.0)
            if above_ratio >= 0.70 and below_ratio >= 0.70:
                has_tok = any(
                    xs[0] <= 0.5 * (_tok_box(t)[0] + _tok_box(t)[2]) <= xs[-1]
                    and ys[r] < 0.5 * (_tok_box(t)[1] + _tok_box(t)[3]) < ys[r + 1]
                    and any(ch.isalnum() for ch in _tok_text(t))
                    for t in tokens
                )
                if not has_tok:
                    split_rows.append(r)
    if not split_rows:
        return [(xs, ys, h_probs, v_probs)]
    chunks: list[tuple[list[int], list[int], list[list[float]], list[list[float]]]] = []
    start_r = 0
    for sr in [*split_rows, len(ys) - 1]:
        end_r = sr if sr != len(ys) - 1 else len(ys) - 1
        if end_r - start_r >= 1:
            sub_y = ys[start_r : end_r + 1]
            sub_h = h_probs[start_r : end_r + 1]
            sub_v = v_probs[start_r:end_r]
            if len(sub_y) >= 2:
                chunks.append((list(xs), sub_y, sub_h, sub_v))
        start_r = sr + 1
    return chunks if chunks else [(xs, ys, h_probs, v_probs)]
