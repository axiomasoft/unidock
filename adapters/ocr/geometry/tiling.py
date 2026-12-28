"""Smart DPI planning, 2048x2048 overlapping tiling, spatial-hash IoU dedup, and OBB unrotation."""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from adapters.common.bbox import box_iou as bbox_iou

TARGET_CAP_HEIGHT_PX = 32.0
MIN_SMART_DPI = 150
MAX_SMART_DPI = 600
SINGLE_PASS_MAX_PIXELS = 12_000_000
TILE_SIZE_PX = 2048
TILE_OVERLAP_PX = 256
MAX_TILES_PER_PAGE = 64
MAX_COORD_PT = 1_000_000_000.0
PT_PER_MM = 72.0 / 25.4


@dataclass(frozen=True)
class SmartDpiPlan:
    dpi: int
    width_px: int
    height_px: int
    pixels: int
    mode: str
    tiles: tuple[tuple[int, int, int, int], ...]
    overlap_px: int
    truncated: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "dpi": self.dpi,
            "width_px": self.width_px,
            "height_px": self.height_px,
            "pixels": self.pixels,
            "mode": self.mode,
            "tile_count": len(self.tiles),
            "tile_size_px": TILE_SIZE_PX if self.mode == "tiled" else None,
            "overlap_px": self.overlap_px,
            "truncated": self.truncated,
        }


def compute_smart_dpi(cap_height_pt: float | None = None, *, cap_height_mm: float | None = None) -> int:
    """Compute bounded DPI in [150, 600] so target glyph cap height maps to ~32 px."""
    if cap_height_mm is not None:
        cap_pt = cap_height_mm * PT_PER_MM
    elif cap_height_pt is not None:
        cap_pt = cap_height_pt
    else:
        cap_pt = 2.5 * PT_PER_MM
    if not math.isfinite(cap_pt) or cap_pt <= 0.25:
        cap_pt = 2.5 * PT_PER_MM
    raw = TARGET_CAP_HEIGHT_PX * 72.0 / cap_pt
    rounded = math.ceil(raw / 10.0) * 10
    return max(MIN_SMART_DPI, min(MAX_SMART_DPI, int(rounded)))


def plan_smart_dpi_and_tiling(
    width_pt: float,
    height_pt: float,
    *,
    cap_height_pt: float | None = None,
    cap_height_mm: float | None = None,
    user_unit: float = 1.0,
) -> SmartDpiPlan:
    """Plan single-pass render (<= 12 Mpx) or overlapping 2048x2048 tiles (<= 64 tiles)."""
    dpi = compute_smart_dpi(cap_height_pt, cap_height_mm=cap_height_mm)
    w_px = max(1, math.ceil(abs(width_pt) * user_unit * dpi / 72.0))
    h_px = max(1, math.ceil(abs(height_pt) * user_unit * dpi / 72.0))
    pixels = w_px * h_px
    if pixels <= SINGLE_PASS_MAX_PIXELS:
        return SmartDpiPlan(
            dpi=dpi,
            width_px=w_px,
            height_px=h_px,
            pixels=pixels,
            mode="single_pass",
            tiles=((0, 0, w_px, h_px),),
            overlap_px=0,
            truncated=False,
        )
    step = TILE_SIZE_PX - TILE_OVERLAP_PX
    tiles: list[tuple[int, int, int, int]] = []
    truncated = False
    y = 0
    while y < h_px:
        th = min(TILE_SIZE_PX, h_px - y)
        x = 0
        while x < w_px:
            tw = min(TILE_SIZE_PX, w_px - x)
            if len(tiles) >= MAX_TILES_PER_PAGE:
                truncated = True
                break
            tiles.append((x, y, tw, th))
            if x + tw >= w_px:
                break
            x += step
        if truncated or y + th >= h_px:
            break
        y += step
    return SmartDpiPlan(
        dpi=dpi,
        width_px=w_px,
        height_px=h_px,
        pixels=pixels,
        mode="tiled",
        tiles=tuple(tiles),
        overlap_px=TILE_OVERLAP_PX,
        truncated=truncated,
    )


def _quad_bbox(quad: list[list[float]] | tuple[tuple[float, float], ...]) -> tuple[float, float, float, float]:
    xs = [p[0] for p in quad]
    ys = [p[1] for p in quad]
    return min(xs), min(ys), max(xs), max(ys)


def _bbox_containment(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    ix0, iy0 = max(a[0], b[0]), max(a[1], b[1])
    ix1, iy1 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, ix1 - ix0) * max(0.0, iy1 - iy0)
    if inter <= 0.0:
        return 0.0
    v_ov = max(0.0, iy1 - iy0)
    min_h = max(1e-6, min(a[3] - a[1], b[3] - b[1]))
    if (v_ov / min_h) < 0.5:
        return 0.0
    area_a = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
    area_b = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    min_area = min(area_a, area_b)
    return inter / min_area if min_area > 0.0 else 0.0


def _bucket_keys(box: tuple[float, float, float, float], cell_size: float) -> list[tuple[int, int]]:
    gx0, gy0 = int(math.floor(box[0] / cell_size)), int(math.floor(box[1] / cell_size))
    gx1, gy1 = int(math.floor(box[2] / cell_size)), int(math.floor(box[3] / cell_size))
    # Cap span to avoid degenerate giant boxes flooding buckets.
    if (gx1 - gx0 + 1) * (gy1 - gy0 + 1) > 64:
        return [(-1, -1)]
    return [(gx, gy) for gx in range(gx0, gx1 + 1) for gy in range(gy0, gy1 + 1)]


def deduplicate_tile_words(
    words: list[dict[str, Any]],
    *,
    iou_threshold: float = 0.45,
    containment_threshold: float = 0.65,
) -> list[dict[str, Any]]:
    """Deduplicate tile seam words using spatial hash buckets, restoring reading order."""
    indexed = list(enumerate(words))

    def _sort_key(item: tuple[int, dict[str, Any]]) -> tuple[int, float, float]:
        _idx, w = item
        txt = str(w.get("text") or "").strip()
        quad = w.get("quad")
        area = 0.0
        if quad and len(quad) == 4:
            bx0, by0, bx1, by1 = _quad_bbox(quad)
            area = max(0.0, bx1 - bx0) * max(0.0, by1 - by0)
        return (len(txt), area, float(w.get("confidence", 0.0)))

    ordered = sorted(indexed, key=_sort_key, reverse=True)
    cell_size = 128.0
    buckets: dict[tuple[int, int], list[int]] = defaultdict(list)
    kept_items: list[tuple[int, dict[str, Any]]] = []
    kept_boxes: list[tuple[float, float, float, float]] = []

    for idx, word in ordered:
        quad = word.get("quad")
        if not quad or len(quad) != 4:
            kept_items.append((idx, word))
            continue
        box = _quad_bbox(quad)
        keys = _bucket_keys(box, cell_size)
        cand_ids: set[int] = set(buckets.get((-1, -1), ()))
        for k in keys:
            cand_ids.update(buckets.get(k, ()))
        if any(
            bbox_iou(box, kept_boxes[cid]) >= iou_threshold
            or _bbox_containment(box, kept_boxes[cid]) >= containment_threshold
            for cid in cand_ids
        ):
            continue
        box_id = len(kept_boxes)
        kept_boxes.append(box)
        kept_items.append((idx, word))
        for k in keys:
            buckets[k].append(box_id)

    def _reading_key(item: tuple[int, dict[str, Any]]) -> tuple[int, int, int, float, float, int]:
        idx, w = item
        quad = w.get("quad")
        x0, y0 = _quad_bbox(quad)[:2] if quad and len(quad) == 4 else (0.0, 0.0)
        return (
            int(w.get("block", 0)),
            int(w.get("paragraph", 0)),
            int(w.get("line", 0)),
            x0,
            y0,
            idx,
        )

    kept_items.sort(key=_reading_key)
    return [w for _, w in kept_items]


def to_pdf_mpt(coord_pt: float) -> int:
    """Convert PDF points to milli-points with quantization error < 0.00051 pt."""
    if not math.isfinite(coord_pt) or abs(coord_pt) > MAX_COORD_PT:
        raise ValueError("coordinate_out_of_bounds")
    return round(coord_pt * 1000.0)


def obb_unrotate_crop(
    image: Any, quad_px: list[tuple[float, float]]
) -> tuple[Any, tuple[float, float, float, float, float, float]]:
    """Unrotate an oriented bounding box (e.g. angled SHX label) to horizontal for OCR."""
    if len(quad_px) != 4:
        raise ValueError("expected_4_point_obb")
    (x0, y0), (x1, y1), (x2, y2), (x3, y3) = quad_px
    angle_deg = math.degrees(math.atan2(y1 - y0, x1 - x0))
    cx = (x0 + x1 + x2 + x3) * 0.25
    cy = (y0 + y1 + y2 + y3) * 0.25
    w = max(1, math.ceil(math.hypot(x1 - x0, y1 - y0)))
    h = max(1, math.ceil(math.hypot(x3 - x0, y3 - y0)))
    rad = math.radians(angle_deg)
    cos_a, sin_a = math.cos(rad), math.sin(rad)
    tx = cx - (w * 0.5) * cos_a + (h * 0.5) * sin_a
    ty = cy - (w * 0.5) * sin_a - (h * 0.5) * cos_a
    coeffs = (cos_a, -sin_a, tx, sin_a, cos_a, ty)
    from PIL import Image

    cropped = image.transform((w, h), Image.Transform.AFFINE, coeffs, resample=Image.Resampling.BICUBIC, fillcolor=255)
    return cropped, coeffs


def stitch_tiled_lines(
    words: list[dict[str, Any]],
    *,
    min_v_overlap: float = 0.55,
    max_h_gap_factor: float = 3.0,
) -> list[dict[str, Any]]:
    """Stitch horizontal text lines split across overlapping tile boundaries back together."""
    if len(words) < 2:
        return list(words)
    items = [dict(w) for w in words]
    by_key: dict[tuple[int, int, int], list[int]] = defaultdict(list)
    for idx, w in enumerate(items):
        q = w.get("quad")
        if not q or len(q) != 4:
            continue
        key = (int(w.get("block", 0)), int(w.get("paragraph", 0)), int(w.get("line", 0)))
        by_key[key].append(idx)
    spans: list[tuple[float, float, float, float, tuple[int, int, int]]] = []
    for key, idxs in by_key.items():
        boxes = [_quad_bbox(items[i]["quad"]) for i in idxs]
        spans.append(
            (
                min(b[0] for b in boxes),
                min(b[1] for b in boxes),
                max(b[2] for b in boxes),
                max(b[3] for b in boxes),
                key,
            )
        )
    spans.sort(key=lambda s: (s[1], s[0]))

    parent: dict[tuple[int, int, int], tuple[int, int, int]] = {s[4]: s[4] for s in spans}

    def _find(k: tuple[int, int, int]) -> tuple[int, int, int]:
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    for i, a in enumerate(spans):
        ax0, ay0, ax1, ay1, ak = a
        ah = max(1.0, ay1 - ay0)
        for b in spans[i + 1 :]:
            bx0, by0, bx1, by1, bk = b
            if ak[0] // 1000 == bk[0] // 1000:
                continue
            bh = max(1.0, by1 - by0)
            v_ov = min(ay1, by1) - max(ay0, by0)
            if v_ov < min_v_overlap * min(ah, bh):
                continue
            left_x1, right_x0 = (ax1, bx0) if ax0 <= bx0 else (bx1, ax0)
            gap = right_x0 - left_x1
            if 0.0 <= gap <= max_h_gap_factor * max(ah, bh):
                ra, rb = _find(ak), _find(bk)
                if ra != rb:
                    target, src = (ra, rb) if (spans_x := (ax0 <= bx0)) else (rb, ra)
                    del spans_x
                    parent[src] = target

    for w in items:
        q = w.get("quad")
        if not q or len(q) != 4:
            continue
        old_k = (int(w.get("block", 0)), int(w.get("paragraph", 0)), int(w.get("line", 0)))
        root_k = _find(old_k)
        if root_k != old_k:
            w["block"], w["paragraph"], w["line"] = root_k
    items.sort(
        key=lambda w: (
            int(w.get("block", 0)),
            int(w.get("paragraph", 0)),
            int(w.get("line", 0)),
            _quad_bbox(w["quad"])[0] if (w.get("quad") and len(w["quad"]) == 4) else 0.0,
        )
    )
    return items


__all__ = [
    "MAX_COORD_PT",
    "MAX_SMART_DPI",
    "MAX_TILES_PER_PAGE",
    "MIN_SMART_DPI",
    "PT_PER_MM",
    "SINGLE_PASS_MAX_PIXELS",
    "TARGET_CAP_HEIGHT_PX",
    "TILE_OVERLAP_PX",
    "TILE_SIZE_PX",
    "SmartDpiPlan",
    "bbox_iou",
    "compute_smart_dpi",
    "deduplicate_tile_words",
    "obb_unrotate_crop",
    "plan_smart_dpi_and_tiling",
    "stitch_tiled_lines",
    "to_pdf_mpt",
]
