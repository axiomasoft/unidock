"""Pure 2D affine geometry primitives for PDF/page coordinate transforms (layer 2)."""

from __future__ import annotations

from decimal import Decimal
import math

from adapters.wire import require

IDENTITY = (1, 0, 0, 1, 0, 0)


def pt(m, p):
    a, b, c, d, e, f = m
    x, y = p
    return a * x + c * y + e, b * x + d * y + f


def inverse(m):
    a, b, c, d, e, f = m
    det = a * d - b * c
    require(all(map(math.isfinite, m)) and abs(det) > 1e-14, "singular")
    return (
        d / det,
        -b / det,
        -c / det,
        a / det,
        (c * f - d * e) / det,
        (b * e - a * f) / det,
    )


def chain(*steps):
    a, b, c, d, e, f = IDENTITY
    for g, h, i, j, k, l in steps:
        a, b, c, d, e, f = (
            g * a + i * b,
            h * a + j * b,
            g * c + i * d,
            h * c + j * d,
            g * e + i * f + k,
            h * e + j * f + l,
        )
    return a, b, c, d, e, f


def corners(rect):
    x, y, r, b = rect
    require(x < r and y < b and all(map(math.isfinite, rect)), "rectangle")
    return [(x, y), (r, y), (r, b), (x, b)]


def bounds(points):
    xs, ys = zip(*points)
    return min(xs), min(ys), max(xs), max(ys)


def decimals(m):
    return [format(Decimal(str(x)).normalize(), "f") if x else "0" for x in m]


def device(geo, dpi):
    u = geo["unit"]
    theta = geo["rotate"] % 360
    raw = geo["crop"]

    def norm(a):
        l, b, r, t = a
        return min(l, r), min(b, t), max(l, r), max(b, t)

    a, b, c, d = norm(geo["media"])
    l, s, r, t = norm(raw)
    crop = max(a, l), max(b, s), min(c, r), min(d, t)
    corners(crop)
    require(0 < u <= 75000 and theta in (0, 90, 180, 270), "pdf_geometry")
    x, y, r, t = [v * u for v in crop]
    m = {
        0: (1, 0, 0, -1, -x, t),
        90: (0, 1, 1, 0, -y, -x),
        180: (-1, 0, 0, 1, r, -y),
        270: (0, -1, -1, 0, t, r),
    }[theta]
    return crop, chain(m, (dpi / 72, 0, 0, dpi / 72, 0, 0))


def turn(angle, before, after):
    radians = math.radians(angle)
    c, s = math.cos(radians), math.sin(radians)
    c, s = (v if abs(v) > 1e-14 else 0 for v in (c, s))
    return chain(
        (1, 0, 0, 1, -before[0] / 2, -before[1] / 2),
        (c, s, -s, c, 0, 0),
        (1, 0, 0, 1, after[0] / 2, after[1] / 2),
    )


__all__ = ["IDENTITY", "bounds", "chain", "corners", "decimals", "device", "inverse", "pt", "turn"]
