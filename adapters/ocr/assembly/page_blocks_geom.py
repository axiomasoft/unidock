"""Geometry projection, upright rotation, line grouping, and role classification for page blocks."""

from __future__ import annotations

from collections.abc import Sequence
import re
from typing import Any

from adapters.common.bbox import horiz_overlap_ratio as _horiz_overlap_ratio, poly_bbox_mpt, union_bbox
from adapters.common.numeric import DASH_TOKENS as _DASH_TOKENS, classify_value_state
from adapters.ocr.geometry.affine import device, pt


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
    assert mat is not None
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


def _group_ocr_lines(
    line_items: list[tuple[str, list[float]]],
    *,
    w_mpt: float,
) -> list[list[tuple[str, list[float]]]]:
    """Group OCR lines geometrically into cohesive blocks, preserving taller earlier columns."""
    if not line_items:
        return []
    ordered = sorted(line_items, key=lambda it: (it[1][1], it[1][0]))
    heights = sorted(max(1.0, bb[3] - bb[1]) for _, bb in ordered)
    h_med = heights[len(heights) // 2]
    max_split_gap = max(1.6 * h_med, 14000.0)
    tight_merge_gap = 1.2 * h_med
    col_gap_limit = 0.08 * max(1.0, w_mpt)
    groups: list[list[tuple[str, list[float]]]] = [[ordered[0]]]
    group_boxes: list[list[float]] = [list(ordered[0][1])]
    for txt, bb in ordered[1:]:
        best_idx = -1
        best_dist = float("inf")
        for gi in range(len(groups) - 1, -1, -1):
            gb = group_boxes[gi]
            dy = bb[1] - gb[3]
            if dy > max_split_gap:
                # Earlier groups may be taller columns extending lower than recent short groups.
                continue
            ov_ratio = _horiz_overlap_ratio(gb, bb)
            h_gap = max(0.0, max(gb[0] - bb[2], bb[0] - gb[2]))
            if ov_ratio == 0.0 and h_gap > col_gap_limit:
                continue
            if dy <= tight_merge_gap and (ov_ratio >= 0.35 or h_gap <= col_gap_limit) and abs(dy) < best_dist:
                best_dist = abs(dy)
                best_idx = gi
        if best_idx >= 0:
            groups[best_idx].append((txt, bb))
            group_boxes[best_idx] = union_bbox([group_boxes[best_idx], bb], group_boxes[best_idx])
        else:
            groups.append([(txt, bb)])
            group_boxes.append(list(bb))
    for grp in groups:
        grp.sort(key=lambda it: (it[1][1], it[1][0]))
    return groups


def _join_block_lines(line_items: Sequence[tuple[str, list[float]]]) -> str:
    rows: list[list[tuple[str, list[float]]]] = []
    for txt, bb in sorted(line_items, key=lambda it: (0.5 * (it[1][1] + it[1][3]), it[1][0])):
        if rows:
            ref = rows[-1][0][1]
            v_ov = min(ref[3], bb[3]) - max(ref[1], bb[1])
            min_h = max(1.0, min(ref[3] - ref[1], bb[3] - bb[1]))
            if v_ov >= 0.5 * min_h:
                rows[-1].append((txt, bb))
                continue
        rows.append([(txt, bb)])
    return "\n".join(" ".join(t for t, _ in sorted(row, key=lambda it: it[1][0])) for row in rows).strip()


def _has_numeric_value(text: str) -> bool:
    for tok in re.split(r"[\s;:()\[\]]+", text or ""):
        if tok and classify_cell_decimal(tok)[1]:
            return True
    return False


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
