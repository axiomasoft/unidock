"""Shared connected-component labeling and 1D morphological raster primitives."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class ConnectedComponent:
    bbox: tuple[int, int, int, int]
    area: int
    pixels: tuple[tuple[int, int], ...] = ()


_NEIGHBORS_4 = ((-1, 0), (1, 0), (0, -1), (0, 1))
_NEIGHBORS_8 = ((-1, -1), (0, -1), (1, -1), (-1, 0), (1, 0), (-1, 1), (0, 1), (1, 1))


def connected_components_mask(
    mask: bytes | bytearray | Sequence[int],
    w: int,
    h: int,
    *,
    connectivity: int = 4,
    min_area: int = 1,
    keep_pixels: bool = False,
) -> list[ConnectedComponent]:
    """Extract connected components from a truthy-foreground flat `w * h` mask."""
    neighbors = _NEIGHBORS_8 if connectivity == 8 else _NEIGHBORS_4
    visited = bytearray(w * h)
    comps: list[ConnectedComponent] = []
    for sy in range(h):
        row = sy * w
        for sx in range(w):
            start = row + sx
            if visited[start] or not mask[start]:
                continue
            visited[start] = 1
            stack = [(sx, sy)]
            min_x = max_x = sx
            min_y = max_y = sy
            area = 0
            pix: list[tuple[int, int]] = []
            while stack:
                cx, cy = stack.pop()
                area += 1
                if keep_pixels:
                    pix.append((cx, cy))
                if cx < min_x:
                    min_x = cx
                if cx > max_x:
                    max_x = cx
                if cy < min_y:
                    min_y = cy
                if cy > max_y:
                    max_y = cy
                for dx, dy in neighbors:
                    nx, ny = cx + dx, cy + dy
                    if 0 <= nx < w and 0 <= ny < h:
                        ni = ny * w + nx
                        if not visited[ni] and mask[ni]:
                            visited[ni] = 1
                            stack.append((nx, ny))
            if area >= min_area:
                comps.append(
                    ConnectedComponent(
                        bbox=(min_x, min_y, max_x + 1, max_y + 1),
                        area=area,
                        pixels=tuple(pix) if keep_pixels else (),
                    )
                )
    return comps


def connected_components_dark(
    gray_bytes: bytes | bytearray,
    w: int,
    h: int,
    *,
    thresh: int = 180,
    connectivity: int = 4,
    min_area: int = 1,
    keep_pixels: bool = False,
) -> list[ConnectedComponent]:
    """Extract connected components of pixels strictly darker than `thresh`."""
    mask = bytearray(1 if b < thresh else 0 for b in gray_bytes)
    return connected_components_mask(
        mask, w, h, connectivity=connectivity, min_area=min_area, keep_pixels=keep_pixels
    )


def morph_close_1d_horizontal(binary: bytes | bytearray, w: int, h: int, k: int = 15) -> bytearray:
    """Fast 1xK morphological closing on ink (0 = ink, 255 = paper) to bridge dashed strokes."""
    half = k // 2
    dil = bytearray([255] * (w * h))
    for y in range(h):
        row = y * w
        last_ink = -k - 1
        for x in range(w):
            if binary[row + x] == 0:
                last_ink = x
            if x - last_ink <= half:
                dil[row + x] = 0
        last_ink = w + k + 1
        for x in range(w - 1, -1, -1):
            if binary[row + x] == 0:
                last_ink = x
            if last_ink - x <= half:
                dil[row + x] = 0
    out = bytearray([255] * (w * h))
    for y in range(h):
        row = y * w
        run = 0
        for x in range(w):
            run = run + 1 if dil[row + x] == 0 else 0
            if run >= k:
                out[row + x - half] = 0
    return out


def morph_open_1d_horizontal(binary: bytes | bytearray, w: int, h: int, k_open: int) -> bytearray:
    """Keep only horizontal ink runs (0 = ink) of length >= k_open; erases short glyphs."""
    out = bytearray([255] * (w * h))
    k = max(2, int(k_open))
    for y in range(h):
        row = y * w
        x = 0
        while x < w:
            if binary[row + x] == 0:
                start = x
                while x < w and binary[row + x] == 0:
                    x += 1
                if x - start >= k:
                    out[row + start : row + x] = b"\x00" * (x - start)
            else:
                x += 1
    return out


def transpose_bytes(data: bytes | bytearray, w: int, h: int) -> bytes:
    """Transpose a flat row-major `w * h` byte image into `h * w`."""
    out = bytearray(w * h)
    for y in range(h):
        row = y * w
        for x in range(w):
            out[x * h + y] = data[row + x]
    return bytes(out)


__all__ = [
    "ConnectedComponent",
    "connected_components_dark",
    "connected_components_mask",
    "morph_close_1d_horizontal",
    "morph_open_1d_horizontal",
    "transpose_bytes",
]
