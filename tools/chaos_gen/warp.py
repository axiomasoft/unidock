"""Exact analytical geometric warp (persp o cyl o rot+skew) with < 0.00051 pt inverse check."""

from __future__ import annotations

import io
import math
import random
from collections.abc import Sequence
from dataclasses import dataclass

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter

from tools.chaos_gen.ir import PageIR

MAX_INVERSE_WARP_ERROR_PT = 0.00051
MPT_PER_PT = 1000.0


@dataclass(frozen=True)
class WarpParams:
    rot_deg: float = 0.0
    skew_x: float = 0.0
    skew_y: float = 0.0
    cyl_radius_pt: float = 2400.0
    cyl_drop_pt: float = 0.0
    persp_kx: float = 0.0
    persp_ky: float = 0.0
    width_pt: float = 595.0
    height_pt: float = 842.0


def warp_params_for_severity(
    severity: str,
    seed: int,
    *,
    width_pt: float = 595.0,
    height_pt: float = 842.0,
) -> WarpParams:
    if severity == "none":
        return WarpParams(width_pt=width_pt, height_pt=height_pt)
    rng = random.Random(seed)  # noqa: S311  # deterministic warp seed, non-crypto
    sign = lambda: -1.0 if rng.random() < 0.5 else 1.0  # noqa: E731
    if severity == "mild":
        return WarpParams(
            rot_deg=sign() * rng.uniform(0.3, 1.5),
            skew_x=sign() * rng.uniform(0.002, 0.012),
            skew_y=sign() * rng.uniform(0.001, 0.008),
            cyl_radius_pt=rng.uniform(2800.0, 4000.0),
            cyl_drop_pt=sign() * rng.uniform(1.0, 4.0),
            persp_kx=sign() * rng.uniform(1e-5, 6e-5),
            persp_ky=sign() * rng.uniform(1e-5, 5e-5),
            width_pt=width_pt,
            height_pt=height_pt,
        )
    if severity == "moderate":
        return WarpParams(
            rot_deg=sign() * rng.uniform(1.5, 4.0),
            skew_x=sign() * rng.uniform(0.012, 0.03),
            skew_y=sign() * rng.uniform(0.008, 0.02),
            cyl_radius_pt=rng.uniform(1800.0, 2800.0),
            cyl_drop_pt=sign() * rng.uniform(4.0, 10.0),
            persp_kx=sign() * rng.uniform(6e-5, 1.8e-4),
            persp_ky=sign() * rng.uniform(5e-5, 1.4e-4),
            width_pt=width_pt,
            height_pt=height_pt,
        )
    return WarpParams(
        rot_deg=sign() * rng.uniform(4.0, 8.5),
        skew_x=sign() * rng.uniform(0.03, 0.065),
        skew_y=sign() * rng.uniform(0.02, 0.045),
        cyl_radius_pt=rng.uniform(1400.0, 1800.0),
        cyl_drop_pt=sign() * rng.uniform(10.0, 20.0),
        persp_kx=sign() * rng.uniform(1.8e-4, 3.2e-4),
        persp_ky=sign() * rng.uniform(1.4e-4, 2.5e-4),
        width_pt=width_pt,
        height_pt=height_pt,
    )


def _linear_matrix(params: WarpParams) -> tuple[float, float, float, float]:
    theta = math.radians(params.rot_deg)
    c, s = math.cos(theta), math.sin(theta)
    # M = R(theta) @ S(skew_x, skew_y)
    a = c + (-s) * params.skew_y
    b = c * params.skew_x + (-s)
    d = s + c * params.skew_y
    e = s * params.skew_x + c
    det = a * e - b * d
    if abs(det) < 1e-9:
        raise ValueError("singular_rot_skew_matrix")
    return a, b, d, e


def forward_warp_pt(x_pt: float, y_pt: float, params: WarpParams) -> tuple[float, float]:
    """Apply W = T_persp o T_cyl o T_rot+skew in points."""
    cx = params.width_pt * 0.5
    cy = params.height_pt * 0.5
    dx, dy = x_pt - cx, y_pt - cy

    # 1. Rotation + skew
    a, b, d, e = _linear_matrix(params)
    ux = a * dx + b * dy
    uy = d * dx + e * dy

    # 2. Cylindrical curvature (exact bijection on |ux| < R * pi/2)
    r = params.cyl_radius_pt
    if r <= 0.0:
        raise ValueError("cyl_radius_pt must be positive")
    ang = ux / r
    if abs(ang) >= math.pi * 0.48:
        raise ValueError("cyl_angle_out_of_bijective_range")
    x1 = r * math.sin(ang)
    y1 = uy + params.cyl_drop_pt * (1.0 - math.cos(ang))

    # 3. Perspective homography
    denom = 1.0 + params.persp_kx * x1 + params.persp_ky * y1
    if denom <= 0.05:
        raise ValueError("perspective_denominator_non_positive")
    px = x1 / denom
    py = y1 / denom
    return cx + px, cy + py


def inverse_warp_pt(x_pt: float, y_pt: float, params: WarpParams) -> tuple[float, float]:
    """Apply exact analytical W^-1 = T_rot+skew^-1 o T_cyl^-1 o T_persp^-1 in points."""
    cx = params.width_pt * 0.5
    cy = params.height_pt * 0.5
    px, py = x_pt - cx, y_pt - cy

    # 1. Exact inverse perspective
    d_inv = 1.0 - params.persp_kx * px - params.persp_ky * py
    if d_inv <= 0.05:
        raise ValueError("inverse_perspective_denominator_non_positive")
    x1 = px / d_inv
    y1 = py / d_inv

    # 2. Exact inverse cylinder
    r = params.cyl_radius_pt
    ratio = x1 / r
    if abs(ratio) >= 0.999:
        raise ValueError("inverse_cyl_out_of_domain")
    ang = math.asin(ratio)
    ux = r * ang
    uy = y1 - params.cyl_drop_pt * (1.0 - math.cos(ang))

    # 3. Exact inverse rotation + skew
    a, b, d, e = _linear_matrix(params)
    det = a * e - b * d
    dx = (e * ux - b * uy) / det
    dy = (-d * ux + a * uy) / det
    return cx + dx, cy + dy


def warp_rect_to_polygon_mpt(
    bbox_mpt: tuple[float, float, float, float],
    params: WarpParams,
) -> tuple[tuple[float, float, float, float], tuple[tuple[float, float], ...]]:
    """Map axis-aligned bbox_mpt to 16-vertex warped polygon_mpt and tight warped bbox_mpt."""
    x0, y0, x1, y1 = (v / MPT_PER_PT for v in bbox_mpt)
    pts_pt: list[tuple[float, float]] = []
    steps = 4
    # 4 edges * 4 samples = 16 unique clockwise vertices
    for i in range(steps):
        t = i / steps
        pts_pt.append((x0 + (x1 - x0) * t, y0))
    for i in range(steps):
        t = i / steps
        pts_pt.append((x1, y0 + (y1 - y0) * t))
    for i in range(steps):
        t = i / steps
        pts_pt.append((x1 - (x1 - x0) * t, y1))
    for i in range(steps):
        t = i / steps
        pts_pt.append((x0, y1 - (y1 - y0) * t))

    warped_mpt = tuple(
        (round(wx * MPT_PER_PT, 3), round(wy * MPT_PER_PT, 3))
        for wx, wy in (forward_warp_pt(px, py, params) for px, py in pts_pt)
    )
    xs = [p[0] for p in warped_mpt]
    ys = [p[1] for p in warped_mpt]
    tight = (min(xs), min(ys), max(xs), max(ys))
    return tight, warped_mpt


def verify_inverse_warp_error(
    params: WarpParams,
    points_mpt: Sequence[tuple[float, float]] | None = None,
    *,
    max_error_pt: float = MAX_INVERSE_WARP_ERROR_PT,
) -> dict[str, float | bool]:
    """Self-check max round-trip error ||W^-1(W(p)) - p||_2 < 0.00051 pt."""
    if points_mpt is None:
        w, h = params.width_pt, params.height_pt
        pts_pt = [(w * fx, h * fy) for fx in (0.02, 0.25, 0.5, 0.75, 0.98) for fy in (0.02, 0.25, 0.5, 0.75, 0.98)]
    else:
        pts_pt = [(x / MPT_PER_PT, y / MPT_PER_PT) for x, y in points_mpt]

    max_err = 0.0
    for px, py in pts_pt:
        wx, wy = forward_warp_pt(px, py, params)
        rx, ry = inverse_warp_pt(wx, wy, params)
        err = math.hypot(rx - px, ry - py)
        if err > max_err:
            max_err = err
    if max_err >= max_error_pt:
        raise ValueError(f"inverse_warp_error_exceeded:{max_err:.8f}>={max_error_pt}")
    return {
        "max_error_pt": max_err,
        "limit_pt": max_error_pt,
        "ok": max_err < max_error_pt,
        "checked_points": len(pts_pt),
    }


def render_and_warp_scan_page(
    page_ir: PageIR,
    params: WarpParams,
    degradation: str,
    seed: int,
    *,
    dpi: int = 72,
) -> bytes:
    """Render PageIR via Pillow, apply exact inverse mesh warp and scan degradation."""
    scale = dpi / 72.0
    w_px = max(64, int(round(params.width_pt * scale)))
    h_px = max(64, int(round(params.height_pt * scale)))
    canvas = Image.new("RGB", (w_px, h_px), (252, 252, 250))
    draw = ImageDraw.Draw(canvas)

    for block in page_ir.blocks:
        if block.visibility == "ocg_off":
            continue
        bx0, by0, bx1, by1 = (v / MPT_PER_PT * scale for v in block.bbox_mpt)
        if block.role == "stamp":
            draw.rectangle((bx0, by0, bx1, by1), outline=(140, 40, 40), width=2)
            draw.text((bx0 + 3, by0 + 3), block.text[:32], fill=(140, 40, 40))
        else:
            draw.rectangle((bx0, by0, bx1, by1), outline=(180, 180, 180), width=1)
            draw.text((bx0 + 3, by0 + 3), block.text[:64], fill=(20, 20, 20))

    # Mesh warp using exact W^-1 mapping destination quad corners to source coordinates.
    grid = 4
    meshes: list[tuple[tuple[int, int, int, int], tuple[float, ...]]] = []
    for gx in range(grid):
        for gy in range(grid):
            dx0 = int(gx * w_px / grid)
            dy0 = int(gy * h_px / grid)
            dx1 = int((gx + 1) * w_px / grid)
            dy1 = int((gy + 1) * h_px / grid)
            quad: list[float] = []
            for qx, qy in ((dx0, dy0), (dx0, dy1), (dx1, dy1), (dx1, dy0)):
                sx_pt, sy_pt = inverse_warp_pt(qx / scale, qy / scale, params)
                quad.extend((sx_pt * scale, sy_pt * scale))
            meshes.append(((dx0, dy0, dx1, dy1), tuple(quad)))

    warped = canvas.transform((w_px, h_px), Image.Transform.MESH, meshes, fillcolor=(245, 245, 242))
    rng = random.Random(seed)  # noqa: S311  # deterministic degradation seed, non-crypto
    fmt = "PNG"
    save_kwargs: dict[str, object] = {}

    if degradation == "low_contrast":
        warped = ImageEnhance.Contrast(warped).enhance(0.55)
    elif degradation == "speckle_jpeg":
        warped = warped.filter(ImageFilter.GaussianBlur(radius=0.6))
        px = warped.load()
        for _ in range(min(400, (w_px * h_px) // 60)):
            rx = rng.randrange(w_px)
            ry = rng.randrange(h_px)
            tone = rng.randint(40, 120)
            px[rx, ry] = (tone, tone, tone)
        fmt = "JPEG"
        save_kwargs = {"quality": 52}
    elif degradation == "bleed_stamp":
        overlay = Image.new("RGB", (w_px, h_px), (255, 255, 255))
        odraw = ImageDraw.Draw(overlay)
        cx, cy = int(w_px * 0.72), int(h_px * 0.78)
        odraw.ellipse((cx - 38, cy - 38, cx + 38, cy + 38), outline=(170, 80, 90), width=3)
        warped = Image.blend(warped, overlay, alpha=0.22)

    buf = io.BytesIO()
    warped.save(buf, format=fmt, **save_kwargs)
    return buf.getvalue()
