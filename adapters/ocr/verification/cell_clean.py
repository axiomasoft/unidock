"""Cached cell border stripping, inset cropping, edge-bleed check, and single-line profiling."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from PIL import Image

from adapters.ocr.contracts.readings import CellCleanResult

DARK_THRESHOLD = 175


@dataclass(frozen=True)
class CellCleanPolicy:
    """Thresholds controlling morphological border stripping and edge-bleed detection."""

    dark_threshold: int = DARK_THRESHOLD
    min_border_frac: float = 0.55
    edge_bleed_frac: float = 0.45
    single_line_max_height: int = 95
    edge_fragment_min_frac: float = 0.25
    edge_fragment_max_thick: int = 4
    edge_fragment_min_aspect: float = 5.0
    edge_fragment_margin: int = 3


def _edge_touching_pixels(
    buf: bytes | bytearray,
    cw: int,
    ch: int,
    *,
    vertical: bool,
    side: str,
    margin: int,
    min_span: int,
    max_thick: int,
    dark_thr: int,
    min_aspect: float = 0.0,
) -> set[tuple[int, int]]:
    visited = bytearray(cw * ch)
    to_erase: set[tuple[int, int]] = set()
    outer_len, inner_len = (cw, ch) if vertical else (ch, cw)
    starts = (
        range(0, min(outer_len, margin)) if side in ("left", "top") else range(max(0, outer_len - margin), outer_len)
    )
    for o0 in starts:
        for i0 in range(inner_len):
            x0, y0 = (o0, i0) if vertical else (i0, o0)
            idx = y0 * cw + x0
            if visited[idx] or buf[idx] >= dark_thr:
                continue
            visited[idx] = 1
            stack = [(x0, y0)]
            comp: list[tuple[int, int]] = []
            min_x = max_x = x0
            min_y = max_y = y0
            while stack:
                cx, cy = stack.pop()
                comp.append((cx, cy))
                min_x, max_x = min(min_x, cx), max(max_x, cx)
                min_y, max_y = min(min_y, cy), max(max_y, cy)
                thick = (max_x - min_x + 1) if vertical else (max_y - min_y + 1)
                if thick > max_thick:
                    break
                for nx, ny in ((cx - 1, cy), (cx + 1, cy), (cx, cy - 1), (cx, cy + 1)):
                    if not (0 <= nx < cw and 0 <= ny < ch):
                        continue
                    coord = nx if vertical else ny
                    if side in ("left", "top") and coord >= margin + max_thick:
                        continue
                    if side in ("right", "bottom") and coord < outer_len - margin - max_thick:
                        continue
                    ni = ny * cw + nx
                    if not visited[ni] and buf[ni] < dark_thr:
                        visited[ni] = 1
                        stack.append((nx, ny))
            span = (max_y - min_y + 1) if vertical else (max_x - min_x + 1)
            thick = (max_x - min_x + 1) if vertical else (max_y - min_y + 1)
            if (
                span >= min_span
                and thick <= max_thick
                and (min_aspect <= 0.0 or (span / max(1, thick)) >= min_aspect)
                and len(comp) < (cw * ch) // 2
            ):
                to_erase.update(comp)
    return to_erase


_DEFAULT_CELL_CLEAN_POLICY = CellCleanPolicy()


def strip_cell_borders(
    crop: Image.Image, *, policy: CellCleanPolicy = _DEFAULT_CELL_CLEAN_POLICY
) -> tuple[Image.Image, dict[str, bool]]:
    """Morphologically erase a cell's own left/right/top/bottom border strokes before OCR."""
    gray = crop if crop.mode == "L" else crop.convert("L")
    cw, ch = gray.size
    flags = {"left": False, "right": False, "top": False, "bottom": False}
    if cw < 6 or ch < 6:
        return gray, flags
    thr = policy.dark_threshold
    buf = bytearray(gray.tobytes())
    mx, my = max(3, min(10, cw // 8)), max(3, min(8, ch // 5))
    min_v, min_h = max(4, int(ch * policy.min_border_frac)), max(4, int(cw * policy.min_border_frac))
    max_vw, max_hh = max(4, min(7, int(cw * 0.14))), max(3, min(6, int(ch * 0.22)))
    v_cols = [
        x
        for x in (*range(mx), *range(max(mx, cw - mx), cw))
        if sum(1 for y in range(ch) if buf[y * cw + x] < thr) >= min_v
    ]
    for x in v_cols:
        flags["left" if x < mx else "right"] = True
    h_rows = [
        y
        for y in (*range(my), *range(max(my, ch - my), ch))
        if sum(1 for x in range(cw) if buf[y * cw + x] < thr) >= min_h
    ]
    for y in h_rows:
        flags["top" if y < my else "bottom"] = True
    frag_min_v = max(12, int(ch * policy.edge_fragment_min_frac))
    frag_margin = min(mx, policy.edge_fragment_margin)
    for side in ("left", "right"):
        pts = _edge_touching_pixels(
            buf, cw, ch, vertical=True, side=side, margin=mx, min_span=min_v, max_thick=max_vw, dark_thr=thr
        )
        frag_pts = _edge_touching_pixels(
            buf,
            cw,
            ch,
            vertical=True,
            side=side,
            margin=frag_margin,
            min_span=frag_min_v,
            max_thick=policy.edge_fragment_max_thick,
            dark_thr=thr,
            min_aspect=policy.edge_fragment_min_aspect,
        )
        if pts or frag_pts:
            flags[side] = True
            for x, y in pts | frag_pts:
                buf[y * cw + x] = 255
    for side in ("top", "bottom"):
        pts = _edge_touching_pixels(
            buf, cw, ch, vertical=False, side=side, margin=my, min_span=min_h, max_thick=max_hh, dark_thr=thr
        )
        if pts:
            flags[side] = True
            for x, y in pts:
                buf[y * cw + x] = 255
    for x in v_cols:
        for y in range(ch):
            buf[y * cw + x] = 255
    for y in h_rows:
        buf[y * cw : (y + 1) * cw] = b"\xff" * cw
    return Image.frombytes("L", (cw, ch), bytes(buf)), flags


def inset_crop(
    image: Image.Image, box: Sequence[int], *, dark_thr: int = DARK_THRESHOLD
) -> tuple[Image.Image | None, tuple[int, int, int, int], tuple[int, int]]:
    """Inset crop by 1-2 px from cell walls and trim one extra dark outer column if needed."""
    left, top, right, bottom = (int(v) for v in box)
    cw, ch = right - left, bottom - top
    ins_x = 2 if cw >= 24 else (1 if cw >= 12 else 0)
    ins_y = 2 if ch >= 24 else (1 if ch >= 12 else 0)
    x0, y0, x1, y1 = left + ins_x, top + ins_y, right - ins_x, bottom - ins_y
    if x1 <= x0 + 2 or y1 <= y0 + 2:
        return None, (left, top, right, bottom), (ins_x, ins_y)
    crop = image.crop((x0, y0, x1, y1)).convert("L")
    wc, hc = crop.size
    if wc >= 8 and hc >= 8:
        raw = crop.tobytes()
        v_thr = max(4, int(hc * 0.55))
        if sum(1 for y in range(hc) if raw[y * wc] < dark_thr) >= v_thr:
            x0 += 1
            ins_x += 1
        if x1 - x0 >= 6 and sum(1 for y in range(hc) if raw[y * wc + (wc - 1)] < dark_thr) >= v_thr:
            x1 -= 1
        crop = image.crop((x0, y0, x1, y1)).convert("L")
    return crop, (x0, y0, x1, y1), (ins_x, ins_y)


def clean_cell_once(
    image: Image.Image,
    box: Sequence[int],
    *,
    cache: dict[tuple[int, tuple[int, int, int, int]], CellCleanResult] | None = None,
    policy: CellCleanPolicy = _DEFAULT_CELL_CLEAN_POLICY,
) -> CellCleanResult:
    """Crop, inset, and border-strip a cell once per `(id(image), box)` using optional per-page cache."""
    key_box = (int(box[0]), int(box[1]), int(box[2]), int(box[3]))
    cache_key = (id(image), key_box)
    if cache is not None and cache_key in cache:
        return cache[cache_key]
    raw_crop, inset_box, (ins_x, ins_y) = inset_crop(image, key_box, dark_thr=policy.dark_threshold)
    if raw_crop is None:
        res = CellCleanResult(
            crop=None, gray=None, ink_ratio=0.0, has_ink=False, border_trimmed=(0, 0, 0, 0), is_empty=True
        )
    else:
        clean_crop, flags = strip_cell_borders(raw_crop, policy=policy)
        data = clean_crop.tobytes()
        dark = sum(1 for v in data if v < policy.dark_threshold)
        ratio = dark / max(1, len(data))
        trimmed = (
            inset_box[0] - key_box[0],
            inset_box[1] - key_box[1],
            key_box[2] - inset_box[2],
            key_box[3] - inset_box[3],
        )
        res = CellCleanResult(
            crop=clean_crop,
            gray=clean_crop,
            ink_ratio=ratio,
            has_ink=dark > 0,
            border_trimmed=(
                int(flags["left"]) + trimmed[0],
                int(flags["top"]) + trimmed[1],
                int(flags["right"]) + trimmed[2],
                int(flags["bottom"]) + trimmed[3],
            ),
            is_empty=dark == 0,
        )
    if cache is not None:
        cache[cache_key] = res
    return res


def has_edge_ink_bleed(
    image: Image.Image, box: Sequence[int], *, policy: CellCleanPolicy = _DEFAULT_CELL_CLEAN_POLICY
) -> bool:
    """True when dark vertical stroke ink intrudes within 0..5 px of left or right cell wall."""
    left, top, right, bottom = (int(v) for v in box)
    left, top = max(0, min(image.width - 1, left)), max(0, min(image.height - 1, top))
    right, bottom = max(left + 1, min(image.width, right)), max(top + 1, min(image.height, bottom))
    cw, ch = right - left, bottom - top
    if cw < 12 or ch < 12:
        return False
    raw = image.crop((left, top, right, bottom)).convert("L").tobytes()
    band_w = min(5, max(3, cw // 10))
    v_thr = max(4, int(ch * policy.edge_bleed_frac))
    return any(
        sum(1 for y in range(ch) if raw[y * cw + x] < policy.dark_threshold) >= v_thr
        for x in (*range(band_w), *range(cw - band_w, cw))
    )


def is_single_text_line(clean_crop: Image.Image, *, policy: CellCleanPolicy = _DEFAULT_CELL_CLEAN_POLICY) -> bool:
    """Return True if cleaned crop has at most 1 main horizontal text band (+ optional superscript)."""
    gray = clean_crop if clean_crop.mode == "L" else clean_crop.convert("L")
    cw, ch = gray.size
    if ch >= policy.single_line_max_height:
        return False
    if cw < 4 or ch < 4:
        return True
    raw = gray.tobytes()
    row_dark = [sum(1 for x in range(cw) if raw[y * cw + x] < policy.dark_threshold) for y in range(ch)]
    bands: list[tuple[int, int]] = []
    start = None
    for y, cnt in enumerate(row_dark):
        if cnt >= 1 and start is None:
            start = y
        elif cnt < 1 and start is not None:
            if y - start >= 2:
                bands.append((start, y))
            start = None
    if start is not None and ch - start >= 2:
        bands.append((start, ch))
    if len(bands) <= 1:
        return True
    heights = sorted(b - a for a, b in bands)
    return (
        len(bands) == 2
        and heights[0] <= max(4, int(0.55 * heights[1]))
        and (bands[1][0] - bands[0][1]) <= max(5, int(0.45 * heights[1]))
    )


__all__ = [
    "CellCleanPolicy",
    "DARK_THRESHOLD",
    "clean_cell_once",
    "has_edge_ink_bleed",
    "inset_crop",
    "is_single_text_line",
    "strip_cell_borders",
]
