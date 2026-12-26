"""Mitchell-Netravali (`B=1/3, C=1/3`) single-pass remap, `Box/Area` downscale, and crop upscale."""

from __future__ import annotations

import math

from PIL import Image

from adapters.ocr.geometry.dag import Affine2D

CROP_UPSCALE_CAP_PX = 22.0
CROP_UPSCALE_TARGET_PX = 30.0
CROP_WHITE_BORDER_PX = 12
VECTOR_RERENDER_CAP_PT = 8.0
VECTOR_RERENDER_DPI = 400


def mitchell_netravali_weight(x: float) -> float:
    ax = abs(x)
    if ax < 1.0:
        return ((7.0 / 6.0) * ax - 2.0) * ax * ax + 8.0 / 9.0
    if ax < 2.0:
        return ((-7.0 / 18.0) * ax + 2.0) * ax * ax - (10.0 / 3.0) * ax + 16.0 / 9.0
    return 0.0


def box_area_downscale(image: Image.Image, max_dim: int = 1280) -> Image.Image:
    w, h = image.size
    if max(w, h) <= max_dim:
        return image
    scale = max_dim / float(max(w, h))
    nw = max(1, round(w * scale))
    nh = max(1, round(h * scale))
    return image.resize((nw, nh), Image.Resampling.BOX)


def _sample_mn_luma(pixels: bytes, w: int, h: int, sx: float, sy: float) -> int:
    if sx < -0.5 or sy < -0.5 or sx > w - 0.5 or sy > h - 0.5:
        return 255
    ix = math.floor(sx)
    iy = math.floor(sy)
    fx = sx - ix
    fy = sy - iy
    wx = [mitchell_netravali_weight(k - fx) for k in (-1, 0, 1, 2)]
    wy = [mitchell_netravali_weight(k - fy) for k in (-1, 0, 1, 2)]
    swx = sum(wx) or 1.0
    swy = sum(wy) or 1.0
    acc = 0.0
    for ky in range(4):
        py = min(max(iy - 1 + ky, 0), h - 1)
        row = py * w
        line = 0.0
        for kx in range(4):
            px = min(max(ix - 1 + kx, 0), w - 1)
            line += (wx[kx] / swx) * pixels[row + px]
        acc += (wy[ky] / swy) * line
    return max(0, min(255, round(acc)))


def fused_remap_single_pass(
    image: Image.Image,
    forward_affine: Affine2D,
    out_size: tuple[int, int],
    *,
    fill: int | tuple[int, ...] = 255,
) -> Image.Image:
    """Single-pass inverse affine remap using Mitchell-Netravali (`B=1/3, C=1/3`) cubic kernel.

    Replaces sequential `crop -> rotate -> deskew -> resize -> pad` chains and avoids `LANCZOS`.
    """
    dst_w, dst_h = out_size
    inv = forward_affine.inverse()
    if image.mode == "L" and dst_w * dst_h <= 250_000:
        w, h = image.size
        src = image.tobytes()
        a, b, c, d, e, f = inv.m
        out = bytearray(dst_w * dst_h)
        for dy in range(dst_h):
            sx = c * dy + e
            sy = d * dy + f
            row = dy * dst_w
            for dx in range(dst_w):
                out[row + dx] = _sample_mn_luma(src, w, h, sx, sy)
                sx += a
                sy += b
        return Image.frombytes("L", (dst_w, dst_h), bytes(out))
    # For large full-page images, use Pillow's single-pass BICUBIC affine warp (no Lanczos ringing).
    a, b, c, d, e, f = inv.m
    fill_val: int | tuple[int, ...] = (
        fill if isinstance(fill, tuple) or image.mode == "L" else (fill,) * len(image.getbands())
    )
    return image.transform(
        (dst_w, dst_h),
        Image.Transform.AFFINE,
        (a, c, e, b, d, f),
        resample=Image.Resampling.BICUBIC,
        fillcolor=fill_val,
    )


def upscale_crop_if_small(
    crop: Image.Image,
    median_cap_px: float | None = None,
    *,
    min_ratio: float = 1.0,
    pad: int | None = None,
) -> tuple[Image.Image, Affine2D]:
    """Upscale small glyph crops (`median_cap_px < 22`) to `~30 px` + `12 px` white border."""
    ratio = min_ratio
    if median_cap_px is not None and 0.0 < median_cap_px < CROP_UPSCALE_CAP_PX:
        ratio = max(ratio, min(4.0, CROP_UPSCALE_TARGET_PX / median_cap_px))
    border = (CROP_WHITE_BORDER_PX if ratio > 1.0 else 0) if pad is None else pad
    uw = max(1, round(crop.width * ratio))
    uh = max(1, round(crop.height * ratio))
    dst_w = uw + 2 * border
    dst_h = uh + 2 * border
    fwd = Affine2D.translate(border, border).then(
        Affine2D.scale(uw / max(crop.width, 1), uh / max(crop.height, 1))
    )
    out = fused_remap_single_pass(crop, fwd, (dst_w, dst_h), fill=255)
    return out, fwd


def needs_vector_rerender(median_cap_pt: float) -> bool:
    return 0.0 < median_cap_pt < VECTOR_RERENDER_CAP_PT
