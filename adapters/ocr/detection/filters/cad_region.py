"""Geometric CAD floor-plan filter separating diagrams from multi-cell data tables."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from adapters.common.bbox import tok_box as _tok_box
from adapters.common.bbox import tok_text as _tok_text
from adapters.ocr.detection.config import CadFilterPolicy

_DEFAULT_CAD_FILTER_POLICY = CadFilterPolicy()


def is_cad_drawing_region(
    lines_bin: Any,
    xs: Sequence[int],
    ys: Sequence[int],
    rects: Sequence[tuple[int, int, int, int]],
    tokens: Sequence[Any],
    *,
    policy: CadFilterPolicy = _DEFAULT_CAD_FILTER_POLICY,
) -> bool:
    """Reject CAD floor-plans/diagrams masquerading as multi-cell tables (purely geometric)."""
    n_cols = len(xs) - 1
    if len(rects) < policy.min_rects or n_cols < policy.min_cols:
        return False
    tx0, ty0, tx1, ty1 = int(xs[0]), int(ys[0]), int(xs[-1]), int(ys[-1])
    t_area = max(1.0, float((tx1 - tx0) * (ty1 - ty0)))
    in_toks = [
        t
        for t in tokens
        if _tok_box(t)[2] > tx0 and _tok_box(t)[0] < tx1 and _tok_box(t)[3] > ty0 and _tok_box(t)[1] < ty1
    ]
    clean_toks = [
        t
        for t in in_toks
        if max(0.0, _tok_box(t)[2] - _tok_box(t)[0]) * max(0.0, _tok_box(t)[3] - _tok_box(t)[1]) <= 0.25 * t_area
        and (al := sum(1 for ch in _tok_text(t).strip() if ch.isalnum())) >= 2
        and (al / max(1, len(_tok_text(t).strip()))) >= 0.65
    ]
    tok_area = sum(
        max(0.0, min(_tok_box(t)[2], tx1) - max(_tok_box(t)[0], tx0))
        * max(0.0, min(_tok_box(t)[3], ty1) - max(_tok_box(t)[1], ty0))
        for t in clean_toks
    )
    cell_lens, garbage = [], 0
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
            al = sum(1 for ch in joined if ch.isalnum())
            if al <= 3 or (al / len(joined)) < 0.70:
                garbage += 1
    pop_ratio = len(cell_lens) / max(1, len(rects))
    garb_ratio = garbage / max(1, len(cell_lens))
    low_text = (
        (tok_area / t_area < policy.low_tok_density)
        or (pop_ratio < policy.low_pop_ratio)
        or (pop_ratio < policy.med_pop_ratio and garb_ratio >= policy.garbage_ratio)
    )
    if not low_text or lines_bin is None:
        return False
    w, h = lines_bin.size
    x0, y0 = max(0, min(w - 1, tx0)), max(0, min(h - 1, ty0))
    x1, y1 = max(x0 + 1, min(w, tx1)), max(y0 + 1, min(h, ty1))
    sub = lines_bin.crop((x0, y0, x1, y1))
    sw, sh = sub.size
    raw = sub.tobytes()
    near_y = {yy for y in ys for yy in range(max(0, y - y0 - 3), min(sh, y - y0 + 4))}
    near_x = {xx for x in xs for xx in range(max(0, x - x0 - 3), min(sw, x - x0 + 4))}
    tok_boxes = [
        (_tok_box(t)[0] - x0 - 3, _tok_box(t)[1] - y0 - 3, _tok_box(t)[2] - x0 + 3, _tok_box(t)[3] - y0 + 3)
        for t in clean_toks
    ]
    non_grid_ink = non_grid_non_text = 0
    for yy in range(sh):
        if yy in near_y:
            continue
        row = yy * sw
        for xx in range(sw):
            if raw[row + xx] < 128 and xx not in near_x:
                non_grid_ink += 1
                if not any(bx0 <= xx <= bx1 and by0 <= yy <= by1 for bx0, by0, bx1, by1 in tok_boxes):
                    non_grid_non_text += 1
    return non_grid_ink >= 30 and (non_grid_non_text / non_grid_ink) > policy.non_grid_ink_ratio


__all__ = ["is_cad_drawing_region"]
