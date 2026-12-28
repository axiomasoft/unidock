"""Geometry projection, upright rotation, line grouping, and role classification for page blocks."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from adapters.common.bbox import group_boxes_into_lines, poly_bbox_mpt, union_bbox
from adapters.common.bbox import horiz_overlap_ratio as _horiz_overlap_ratio
from adapters.common.numeric import DASH_TOKENS as _DASH_TOKENS
from adapters.common.numeric import classify_value_state
from adapters.ocr.assembly.config import BlockGroupingPolicy
from adapters.ocr.geometry.affine import device, pt

_DEFAULT_BLOCK_GROUPING_POLICY = BlockGroupingPolicy()


def _parse_crop(raw_crop: Any) -> list[float] | None:
    if not isinstance(raw_crop, Sequence) or isinstance(raw_crop, (str, bytes)) or len(raw_crop) != 4:
        return None
    try:
        vals = [float(v) for v in raw_crop]
    except (TypeError, ValueError):
        return None
    return None if (vals[0] == vals[2] or vals[1] == vals[3]) else vals


def compute_page_device_matrix(
    crop: list[float] | None,
    *,
    unit: float,
    rotate: int,
) -> tuple[float, float, float, float, float, float] | None:
    """Compute the 72-DPI PDF-to-visual projection matrix once per page."""
    if crop is None:
        return None
    rot = rotate % 360
    rot = rot if rot in (0, 90, 180, 270) else 0
    geo = {"media": crop, "crop": crop, "unit": unit if unit > 0 else 1.0, "rotate": rot}
    _, mat = device(geo, 72)
    return mat


def pdf_mpt_poly_to_visual_bbox(
    poly: Sequence[Sequence[float]] | None,
    *,
    crop: list[float] | None,
    unit: float,
    rotate: int,
    w_mpt: float,
    h_mpt: float,
    device_matrix: tuple[float, float, float, float, float, float] | None = None,
) -> list[float]:
    """Project PDF user-space polygon (mpt, Y-up) into visual top-down bbox (mpt, Y-down)."""
    if not poly:
        return [0.0, 0.0, min(w_mpt, 100000.0), min(h_mpt, 20000.0)]
    if crop is None:
        return poly_bbox_mpt(poly)
    mat = device_matrix if device_matrix is not None else compute_page_device_matrix(crop, unit=unit, rotate=rotate)
    if mat is None:
        raise RuntimeError("page_device_matrix_unavailable")
    vis_pts = [pt(mat, (float(p[0]) / 1000.0, float(p[1]) / 1000.0)) for p in poly]
    xs = [max(0.0, min(w_mpt, vx * 1000.0)) for vx, _ in vis_pts]
    ys = [max(0.0, min(h_mpt, vy * 1000.0)) for _, vy in vis_pts]
    x0, x1 = min(xs), max(xs)
    y0, y1 = min(ys), max(ys)
    return [round(x0, 2), round(y0, 2), round(max(x0, x1), 2), round(max(y0, y1), 2)]


def classify_cell_decimal(text: str) -> tuple[str, bool]:
    """Return exact (value_state, is_critical_numeric) using Decimal (no float)."""
    state, is_num, _val = classify_value_state(text)
    return state, is_num


def to_upright_bbox(
    bbox: Sequence[float],
    *,
    w_mpt: float,
    h_mpt: float,
    corr_cw: int,
) -> tuple[list[float], float, float]:
    """Rotate a visual bbox into upright reading space for line grouping & role classification."""
    x0, y0, x1, y1 = (float(v) for v in bbox)
    rot = corr_cw % 360
    if rot == 270:
        return [y0, w_mpt - x1, y1, w_mpt - x0], h_mpt, w_mpt
    if rot == 90:
        return [h_mpt - y1, x0, h_mpt - y0, x1], h_mpt, w_mpt
    if rot == 180:
        return [w_mpt - x1, h_mpt - y1, w_mpt - x0, h_mpt - y0], w_mpt, h_mpt
    return [x0, y0, x1, y1], w_mpt, h_mpt


def _median_value(vals: list[float]) -> float:
    s = sorted(vals)
    m = len(s) // 2
    return s[m] if (len(s) % 2 == 1) else 0.5 * (s[m - 1] + s[m])


def _is_caption_line(
    txt: str,
    bb: Sequence[float],
    prev_bb: Sequence[float] | None,
    h_med: float,
    body_left: float,
    w_mpt: float,
    policy: BlockGroupingPolicy,
) -> bool:
    bb_h = max(1.0, bb[3] - bb[1])
    bb_w = max(0.0, bb[2] - bb[0])
    s = txt.strip()
    is_paren = s.startswith("(") or s.endswith(")")
    if not is_paren and len(s) < policy.caption_min_chars:
        return False
    if not is_paren and prev_bb is not None and (bb[1] - prev_bb[3]) < policy.caption_min_gap_factor * h_med:
        return False
    return (
        bb_h <= policy.caption_max_height_ratio * h_med
        and (bb[0] - body_left) >= policy.caption_min_indent_ratio * w_mpt
        and bb_w <= policy.caption_max_width_ratio * w_mpt
    )


def _is_uppercase_title(text: str) -> bool:
    alphas = [ch for ch in text if ch.isalpha()]
    return len(alphas) >= 6 and (sum(1 for ch in alphas if ch.isupper()) / len(alphas)) >= 0.85


def _can_merge_line_into_group(
    gb: Sequence[float],
    bb: Sequence[float],
    *,
    group_len: int,
    group_text: str,
    group_last_h: float,
    w_mpt: float,
    h_med: float,
    max_split_gap: float,
    tight_merge_gap: float,
    col_gap_limit: float,
    policy: BlockGroupingPolicy,
) -> bool:
    bb_h = max(1.0, bb[3] - bb[1])
    bb_w = max(0.0, bb[2] - bb[0])
    gb_h = max(1.0, gb[3] - gb[1])
    gb_w = max(0.0, gb[2] - gb[0])
    dy = bb[1] - gb[3]
    if dy > max_split_gap or dy > tight_merge_gap:
        return False
    ov_ratio = _horiz_overlap_ratio(gb, bb)
    v_ov = max(0.0, min(gb[3], bb[3]) - max(gb[1], bb[1]))
    h_gap = max(0.0, max(gb[0] - bb[2], bb[0] - gb[2]))
    same_baseline = group_len == 1 and v_ov >= 0.55 * min(gb_h, bb_h)
    eff_col_gap = (policy.same_line_gap_width_ratio * max(1.0, w_mpt)) if same_baseline else col_gap_limit
    if ov_ratio == 0.0 and h_gap > eff_col_gap:
        return False
    if not (ov_ratio >= policy.horiz_overlap_min or h_gap <= eff_col_gap):
        return False
    wide_to_narrow = (
        gb_w >= policy.wide_row_width_ratio * w_mpt
        and bb_w < policy.narrow_indent_width_ratio * gb_w
        and abs(bb[0] - gb[0]) > policy.narrow_indent_x_factor * h_med
        and dy >= policy.wide_to_narrow_max_dy_factor * min(group_last_h, bb_h)
    )
    narrow_upper_title = (
        group_len == 1
        and gb_w < policy.narrow_to_wide_width_ratio * bb_w
        and dy >= policy.narrow_to_wide_min_dy_factor * h_med
        and _is_uppercase_title(group_text)
    )
    return not (wide_to_narrow or narrow_upper_title)


def _group_ocr_lines(
    line_items: list[tuple[str, list[float]]],
    *,
    w_mpt: float,
    policy: BlockGroupingPolicy = _DEFAULT_BLOCK_GROUPING_POLICY,
) -> list[list[tuple[str, list[float]]]]:
    """Group OCR lines geometrically while isolating wide-to-narrow breaks and small captions."""
    if not line_items:
        return []
    ordered = sorted(line_items, key=lambda it: (it[1][1], it[1][0]))
    heights = [max(1.0, bb[3] - bb[1]) for _, bb in ordered]
    h_med = _median_value(heights)
    full_lefts = sorted(bb[0] for _, bb in ordered if max(1.0, bb[3] - bb[1]) >= 0.80 * h_med)
    body_left = full_lefts[len(full_lefts) // 4] if full_lefts else ordered[0][1][0]
    cap_flags = [
        _is_caption_line(
            txt,
            bb,
            ordered[i - 1][1] if i > 0 else None,
            h_med,
            body_left,
            w_mpt,
            policy,
        )
        for i, (txt, bb) in enumerate(ordered)
    ]

    max_split_gap = max(policy.max_split_gap_factor * h_med, policy.max_split_gap_min_mpt)
    tight_merge_gap = policy.tight_merge_gap_factor * h_med
    col_gap_limit = policy.col_gap_width_ratio * max(1.0, w_mpt)
    groups: list[list[tuple[str, list[float]]]] = [[ordered[0]]]
    group_boxes: list[list[float]] = [list(ordered[0][1])]
    group_last_h: list[float] = [max(1.0, ordered[0][1][3] - ordered[0][1][1])]
    group_is_cap: list[bool] = [cap_flags[0]]

    for (txt, bb), is_cap in zip(ordered[1:], cap_flags[1:], strict=False):
        bb_h = max(1.0, bb[3] - bb[1])
        best_idx, best_dist = -1, float("inf")
        for gi in range(len(groups) - 1, -1, -1):
            if group_is_cap[gi] != is_cap:
                continue
            gb = group_boxes[gi]
            if not _can_merge_line_into_group(
                gb,
                bb,
                group_len=len(groups[gi]),
                group_text=groups[gi][0][0],
                group_last_h=group_last_h[gi],
                w_mpt=w_mpt,
                h_med=h_med,
                max_split_gap=max_split_gap,
                tight_merge_gap=tight_merge_gap,
                col_gap_limit=col_gap_limit,
                policy=policy,
            ):
                continue
            dy = bb[1] - gb[3]
            if abs(dy) < best_dist:
                best_dist, best_idx = abs(dy), gi
        if best_idx >= 0:
            groups[best_idx].append((txt, bb))
            group_boxes[best_idx] = union_bbox([group_boxes[best_idx], bb], group_boxes[best_idx])
            group_last_h[best_idx] = bb_h
        else:
            groups.append([(txt, bb)])
            group_boxes.append(list(bb))
            group_last_h.append(bb_h)
            group_is_cap.append(is_cap)
    for grp in groups:
        grp.sort(key=lambda it: (it[1][1], it[1][0]))
    return groups


def _join_block_lines(line_items: Sequence[tuple[str, list[float]]]) -> str:
    rows = group_boxes_into_lines(line_items, lambda it: it[1])
    return "\n".join(" ".join(t for t, _ in row) for row in rows).strip()


def _has_numeric_value(text: str) -> bool:
    return any(tok and classify_cell_decimal(tok)[1] for tok in re.split(r"[\s;:()\[\]]+", text or ""))


def _assign_block_role(bbox: Sequence[float], text: str, *, w_mpt: float, h_mpt: float, h_med: float) -> str:
    bh = max(0.0, bbox[3] - bbox[1])
    centered = abs(0.5 * (bbox[0] + bbox[2]) - 0.5 * w_mpt) <= 0.18 * w_mpt
    alpha_count = sum(1 for ch in text if ch.isalpha())
    if bbox[3] <= h_mpt * 0.12 and len(text) <= 160:
        return "header"
    if bbox[0] >= w_mpt * 0.50 and bbox[3] <= h_mpt * 0.22 and len(text) <= 220:
        return "header"
    if (
        bbox[1] < h_mpt * 0.25
        and (centered or bh >= 1.25 * h_med)
        and len(text) <= 180
        and "\n" not in text
        and (not _has_numeric_value(text) or alpha_count >= 4)
    ):
        return "title"
    s_strip = text.strip()
    if (
        bh <= 0.75 * h_med
        and "\n" not in s_strip
        and centered
        and bbox[1] > h_mpt * 0.20
        and len(s_strip) >= 4
        and (s_strip.startswith("(") or s_strip.endswith(")"))
    ):
        return "footnote"
    return "footnote" if bbox[1] >= h_mpt * 0.92 else "paragraph"


__all__ = [
    "_DASH_TOKENS",
    "_assign_block_role",
    "_group_ocr_lines",
    "_has_numeric_value",
    "_horiz_overlap_ratio",
    "_join_block_lines",
    "_parse_crop",
    "classify_cell_decimal",
    "compute_page_device_matrix",
    "pdf_mpt_poly_to_visual_bbox",
    "poly_bbox_mpt",
    "to_upright_bbox",
    "union_bbox",
]
