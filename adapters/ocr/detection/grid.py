"""Conservative first-pass hypotheses from ruled lines. No field interpretation."""

from __future__ import annotations

from PIL import Image


def projection(image: Image.Image) -> list[int]:
    gray = image if image.mode == "L" else image.convert("L")
    return [255 - x for x in gray.resize((1, gray.height), Image.Resampling.BOX).tobytes()]


def skew(image: Image.Image) -> float:
    """Full-range `(-45°, +45°]` deskew replacing the legacy `±2.5°` ceiling."""
    from adapters.ocr.geometry.skew import estimate_skew

    return estimate_skew(image).angle_deg


def rules(profile, minimum=60):
    lines: list[list[int]] = []
    for pos, value in enumerate(profile):
        if value < minimum:
            continue
        if not lines or pos - lines[-1][-1] > 4:
            lines.append([])
        lines[-1].append(pos)
    return [(line[0] + line[-1]) // 2 for line in lines if line[-1] - line[0] < 16]


def grid(image):
    return rules(projection(image.transpose(Image.Transpose.TRANSPOSE))), rules(projection(image))


def boundary(image, x, top, bottom):
    if bottom - top < 12:
        return None
    strip = image.crop((x - 3, top + 4, x + 4, bottom - 4))
    profile = projection(strip)
    ratio = sum(v >= 24 for v in profile) / len(profile)
    return True if ratio >= 0.7 else False if ratio <= 0.08 else None


def cells(image, xs, ys):
    if not (4 <= len(xs) <= 64 and 4 <= len(ys) <= 256):
        return
    for row, (top, bottom) in enumerate(zip(ys, ys[1:], strict=False)):
        start = None
        for col, x in enumerate(xs):
            line = boundary(image, x, top, bottom)
            if line is None:
                start = None
            if line:
                if start is not None:
                    yield row, start, col, (xs[start], top, x, bottom)
                start = col


def continuation(left, right):
    """Vertical table-continuation check via MSAC-RANSAC + Huber IRLS + Semi-Markov NW."""
    if not (4 <= len(left) <= 128 and 4 <= len(right) <= 128):
        return False
    from adapters.ocr.assembly.stitching.column_align import align_columns_vertical

    return align_columns_vertical(left, right).is_continuation


__all__ = ["boundary", "cells", "continuation", "grid", "projection", "rules", "skew"]
