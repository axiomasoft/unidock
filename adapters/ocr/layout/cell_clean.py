"""Cell-level morphological border cleaning, edge-bleed detection, and single-line profiling."""

from __future__ import annotations

from collections.abc import Sequence

from PIL import Image

DARK_THRESHOLD = 175


def _edge_touching_vertical_pixels(
    buf: bytes | bytearray,
    cw: int,
    ch: int,
    *,
    side: str,
    margin_x: int,
    min_span: int,
    max_width: int,
) -> set[tuple[int, int]]:
    """Find thin vertical connected components touching left/right crop edge (handles slight tilt)."""
    visited = bytearray(cw * ch)
    to_erase: set[tuple[int, int]] = set()
    x_range = range(0, min(cw, margin_x)) if side == "left" else range(max(0, cw - margin_x), cw)
    for y0 in range(ch):
        for x0 in x_range:
            idx = y0 * cw + x0
            if visited[idx] or buf[idx] >= DARK_THRESHOLD:
                continue
            visited[idx] = 1
            stack = [(x0, y0)]
            comp: list[tuple[int, int]] = []
            min_x = max_x = x0
            min_y = max_y = y0
            while stack:
                cx, cy = stack.pop()
                comp.append((cx, cy))
                if cx < min_x:
                    min_x = cx
                if cx > max_x:
                    max_x = cx
                if cy < min_y:
                    min_y = cy
                if cy > max_y:
                    max_y = cy
                if max_x - min_x + 1 > max_width:
                    break
                for nx, ny in ((cx - 1, cy), (cx + 1, cy), (cx, cy - 1), (cx, cy + 1)):
                    if 0 <= nx < cw and 0 <= ny < ch:
                        if side == "left" and nx >= margin_x + max_width:
                            continue
                        if side == "right" and nx < cw - margin_x - max_width:
                            continue
                        ni = ny * cw + nx
                        if not visited[ni] and buf[ni] < DARK_THRESHOLD:
                            visited[ni] = 1
                            stack.append((nx, ny))
            span_y = max_y - min_y + 1
            width_x = max_x - min_x + 1
            if span_y >= min_span and width_x <= max_width and len(comp) < cw * ch // 2:
                to_erase.update(comp)
    return to_erase


def _edge_touching_horizontal_pixels(
    buf: bytes | bytearray,
    cw: int,
    ch: int,
    *,
    side: str,
    margin_y: int,
    min_span: int,
    max_height: int,
) -> set[tuple[int, int]]:
    """Find thin horizontal connected components touching top/bottom crop edge."""
    visited = bytearray(cw * ch)
    to_erase: set[tuple[int, int]] = set()
    y_range = range(0, min(ch, margin_y)) if side == "top" else range(max(0, ch - margin_y), ch)
    for y0 in y_range:
        for x0 in range(cw):
            idx = y0 * cw + x0
            if visited[idx] or buf[idx] >= DARK_THRESHOLD:
                continue
            visited[idx] = 1
            stack = [(x0, y0)]
            comp: list[tuple[int, int]] = []
            min_x = max_x = x0
            min_y = max_y = y0
            while stack:
                cx, cy = stack.pop()
                comp.append((cx, cy))
                if cx < min_x:
                    min_x = cx
                if cx > max_x:
                    max_x = cx
                if cy < min_y:
                    min_y = cy
                if cy > max_y:
                    max_y = cy
                if max_y - min_y + 1 > max_height:
                    break
                for nx, ny in ((cx - 1, cy), (cx + 1, cy), (cx, cy - 1), (cx, cy + 1)):
                    if 0 <= nx < cw and 0 <= ny < ch:
                        if side == "top" and ny >= margin_y + max_height:
                            continue
                        if side == "bottom" and ny < ch - margin_y - max_height:
                            continue
                        ni = ny * cw + nx
                        if not visited[ni] and buf[ni] < DARK_THRESHOLD:
                            visited[ni] = 1
                            stack.append((nx, ny))
            span_x = max_x - min_x + 1
            height_y = max_y - min_y + 1
            if span_x >= min_span and height_y <= max_height and len(comp) < cw * ch // 2:
                to_erase.update(comp)
    return to_erase


def strip_cell_borders(crop: Image.Image) -> tuple[Image.Image, dict[str, bool]]:
    """Morphologically erase a cell's own left/right/top/bottom border strokes before OCR."""
    gray = crop if crop.mode == "L" else crop.convert("L")
    cw, ch = gray.size
    flags = {"left": False, "right": False, "top": False, "bottom": False}
    if cw < 6 or ch < 6:
        return gray, flags

    buf = bytearray(gray.tobytes())
    margin_x = max(3, min(10, cw // 8))
    margin_y = max(3, min(8, ch // 5))
    min_v = max(4, int(ch * 0.55))
    min_h = max(4, int(cw * 0.55))
    max_vw = max(4, min(7, int(cw * 0.14)))
    max_hh = max(3, min(6, int(ch * 0.22)))

    # 1. Strong full-column / full-row border projection inside outer margins.
    v_cols_to_clear: list[int] = []
    for x in range(margin_x):
        if sum(1 for y in range(ch) if buf[y * cw + x] < DARK_THRESHOLD) >= min_v:
            v_cols_to_clear.append(x)
            flags["left"] = True
    for x in range(max(margin_x, cw - margin_x), cw):
        if sum(1 for y in range(ch) if buf[y * cw + x] < DARK_THRESHOLD) >= min_v:
            v_cols_to_clear.append(x)
            flags["right"] = True

    h_rows_to_clear: list[int] = []
    for y in range(margin_y):
        if sum(1 for x in range(cw) if buf[y * cw + x] < DARK_THRESHOLD) >= min_h:
            h_rows_to_clear.append(y)
            flags["top"] = True
    for y in range(max(margin_y, ch - margin_y), ch):
        if sum(1 for x in range(cw) if buf[y * cw + x] < DARK_THRESHOLD) >= min_h:
            h_rows_to_clear.append(y)
            flags["bottom"] = True

    # 2. Tilted/broken border strokes touching crop edges.
    for side in ("left", "right"):
        pts = _edge_touching_vertical_pixels(buf, cw, ch, side=side, margin_x=margin_x, min_span=min_v, max_width=max_vw)
        if pts:
            flags[side] = True
            for x, y in pts:
                buf[y * cw + x] = 255
    for side in ("top", "bottom"):
        pts = _edge_touching_horizontal_pixels(buf, cw, ch, side=side, margin_y=margin_y, min_span=min_h, max_height=max_hh)
        if pts:
            flags[side] = True
            for x, y in pts:
                buf[y * cw + x] = 255

    for x in v_cols_to_clear:
        for y in range(ch):
            buf[y * cw + x] = 255
    for y in h_rows_to_clear:
        buf[y * cw : (y + 1) * cw] = b"\xff" * cw

    return Image.frombytes("L", (cw, ch), bytes(buf)), flags


def has_edge_ink_bleed(image: Image.Image, box: Sequence[int]) -> bool:
    """True when dark vertical stroke ink intrudes within 0..5 px of left or right cell wall."""
    l, t, r, b = (int(v) for v in box)
    l = max(0, min(image.width - 1, l))
    t = max(0, min(image.height - 1, t))
    r = max(l + 1, min(image.width, r))
    b = max(t + 1, min(image.height, b))
    cw, ch = r - l, b - t
    if cw < 12 or ch < 12:
        return False
    raw = image.crop((l, t, r, b)).convert("L").tobytes()
    band_w = min(5, max(3, cw // 10))
    v_thr = max(4, int(ch * 0.45))
    for x in (*range(band_w), *range(cw - band_w, cw)):
        if sum(1 for y in range(ch) if raw[y * cw + x] < DARK_THRESHOLD) >= v_thr:
            return True
    return False


def is_single_text_line(clean_crop: Image.Image) -> bool:
    """Return True if cleaned crop has at most 1 main horizontal text band (+ optional superscript)."""
    gray = clean_crop if clean_crop.mode == "L" else clean_crop.convert("L")
    cw, ch = gray.size
    if ch >= 95:
        return False
    if cw < 4 or ch < 4:
        return True
    raw = gray.tobytes()
    row_dark = [sum(1 for x in range(cw) if raw[y * cw + x] < DARK_THRESHOLD) for y in range(ch)]
    bands: list[tuple[int, int]] = []
    start = None
    for y, cnt in enumerate(row_dark):
        if cnt >= 1:
            if start is None:
                start = y
        elif start is not None:
            if y - start >= 2:
                bands.append((start, y))
            start = None
    if start is not None and ch - start >= 2:
        bands.append((start, ch))
    if len(bands) <= 1:
        return True
    heights = sorted(b - a for a, b in bands)
    if len(bands) == 2 and heights[0] <= max(4, int(0.55 * heights[1])):
        # Allow a raised superscript/accent band closely paired with the main baseline.
        gap = bands[1][0] - bands[0][1]
        if gap <= max(5, int(0.45 * heights[1])):
            return True
    return False
