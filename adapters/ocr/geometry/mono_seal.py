"""Geometric detector for monochrome circular stamps (layered on top of CIELAB chromatic seals)."""

from __future__ import annotations

from collections.abc import Sequence
import math
from typing import Any

from PIL import Image


def _iou(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> float:
    ix0, iy0 = max(a[0], b[0]), max(a[1], b[1])
    ix1, iy1 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0, ix1 - ix0) * max(0, iy1 - iy0)
    if inter <= 0:
        return 0.0
    ua = max(1, (a[2] - a[0]) * (a[3] - a[1]))
    ub = max(1, (b[2] - b[0]) * (b[3] - b[1]))
    return inter / max(1, ua + ub - inter)


def _strip_long_lines_mask(dark: list[bytearray], w: int, h: int, min_len: int = 35) -> list[bytearray]:
    """Erase long straight H/V table gridline runs so intersections never trigger false circles."""
    out = [bytearray(row) for row in dark]
    for y in range(h):
        row = dark[y]
        x = 0
        while x < w:
            if row[x]:
                sx = x
                while x < w and row[x]:
                    x += 1
                if x - sx >= min_len:
                    for xx in range(sx, x):
                        out[y][xx] = 0
            else:
                x += 1
    for x in range(w):
        y = 0
        while y < h:
            if dark[y][x]:
                sy = y
                while y < h and dark[y][x]:
                    y += 1
                if y - sy >= min_len:
                    for yy in range(sy, y):
                        out[yy][x] = 0
            else:
                y += 1
    return out


def _score_ring(cov: float, out_d: float, interior: float, row_stripe: float) -> float | None:
    if cov < 0.78:
        return None
    if not (0.03 <= interior < 0.38):
        return None
    if row_stripe > 0.72:
        return None
    ring_dens = cov * 0.55
    contrast = ring_dens / max(0.04, out_d)
    if contrast < 2.2:
        return None
    return min(0.96, 0.55 + 0.40 * cov)


def _detect_rings_numpy(
    np: Any,
    ink_arr: Any,
    min_r: int,
    max_r: int,
    scale: float,
    full_w: int,
    full_h: int,
) -> list[tuple[tuple[int, int, int, int], float, float]]:
    h, w = ink_arr.shape
    angles = np.linspace(0.0, 2.0 * math.pi, 36, endpoint=False)
    cos_a = np.cos(angles)
    sin_a = np.sin(angles)
    outer_r_step = 5
    cands: list[tuple[tuple[int, int, int, int], float, float]] = []
    r_step = max(2, (max_r - min_r) // 7)
    stride = 5
    for r in range(min_r, max_r + 1, r_step):
        dx_out = np.round((r + outer_r_step) * cos_a).astype(np.int32)
        dy_out = np.round((r + outer_r_step) * sin_a).astype(np.int32)
        ys = np.arange(r + outer_r_step, h - r - outer_r_step, stride)
        xs = np.arange(r + outer_r_step, w - r - outer_r_step, stride)
        if ys.size == 0 or xs.size == 0:
            continue
        gy, gx = np.meshgrid(ys, xs, indexing="ij")
        gy_f, gx_f = gy.ravel(), gx.ravel()
        ring_hits = np.zeros((gx_f.size, 36), dtype=np.bool_)
        for dr in (-1, 0, 1):
            rx = np.clip(np.round((r + dr) * cos_a).astype(np.int32)[None, :] + gx_f[:, None], 0, w - 1)
            ry = np.clip(np.round((r + dr) * sin_a).astype(np.int32)[None, :] + gy_f[:, None], 0, h - 1)
            ring_hits |= ink_arr[ry, rx]
        cov = ring_hits.mean(axis=1)
        cand_mask = cov >= 0.78
        if not np.any(cand_mask):
            continue
        for idx in np.nonzero(cand_mask)[0]:
            hits36 = ring_hits[idx]
            if any(hits36[q * 9 : (q + 1) * 9].mean() < 0.65 for q in range(4)):
                continue
            cx, cy = int(gx_f[idx]), int(gy_f[idx])
            out_d = float(ink_arr[np.clip(cy + dy_out, 0, h - 1), np.clip(cx + dx_out, 0, w - 1)].mean())
            sub = ink_arr[max(0, cy - r + 2) : min(h, cy + r - 2), max(0, cx - r + 2) : min(w, cx + r - 2)]
            if sub.size == 0:
                continue
            interior = float(sub.mean())
            row_stripe = float(sub.mean(axis=1).max())
            conf = _score_ring(float(cov[idx]), out_d, interior, row_stripe)
            if conf is None:
                continue
            fx0 = max(0, int(round((cx - r - 2) / scale)))
            fy0 = max(0, int(round((cy - r - 2) / scale)))
            fx1 = min(full_w, int(round((cx + r + 2) / scale)))
            fy1 = min(full_h, int(round((cy + r + 2) / scale)))
            cands.append(((fx0, fy0, fx1, fy1), round(interior, 4), round(conf, 4)))
    return cands


def detect_monochrome_circular_seals(
    gray: Image.Image,
    *,
    exclude_boxes: Sequence[tuple[int, int, int, int]] = (),
    seal_cls: Any = None,
    max_seals: int = 4,
) -> tuple[Any, ...]:
    """Detect monochrome circular stamps on full-resolution pages (`min(w, h) >= 400`)."""
    full_w, full_h = gray.size
    if min(full_w, full_h) < 400:
        return ()
    if seal_cls is None:
        from adapters.ocr.geometry.color import SealCandidate as seal_cls  # noqa: N813
    max_dim = 400
    scale = max_dim / float(max(full_w, full_h))
    sw = max(32, int(round(full_w * scale)))
    sh = max(32, int(round(full_h * scale)))
    small = gray.convert("L").resize((sw, sh), Image.Resampling.BOX)
    raw = small.tobytes()
    dark = [bytearray(1 if raw[y * sw + x] < 185 else 0 for x in range(sw)) for y in range(sh)]
    cleaned = _strip_long_lines_mask(dark, sw, sh, min_len=35)
    min_r = max(16, int(round(0.055 * min(sw, sh))))
    max_r = max(min_r + 2, int(round(0.115 * min(sw, sh))))

    try:
        import numpy as np  # type: ignore[import-not-found]
        ink_arr = np.array(cleaned, dtype=np.bool_)
        raw_cands = _detect_rings_numpy(np, ink_arr, min_r, max_r, scale, full_w, full_h)
    except Exception:
        angles = [2.0 * math.pi * k / 36.0 for k in range(36)]
        trig = [(math.cos(a), math.sin(a)) for a in angles]
        raw_cands = []
        for r in range(min_r, max_r + 1, max(2, (max_r - min_r) // 7)):
            for cy in range(r + 5, sh - r - 5, 5):
                for cx in range(r + 5, sw - r - 5, 5):
                    hits = 0
                    q_hits = [0, 0, 0, 0]
                    for k, (ca, sa) in enumerate(trig):
                        hit = False
                        for dr in (-1, 0, 1):
                            rx = cx + int(round((r + dr) * ca))
                            ry = cy + int(round((r + dr) * sa))
                            if 0 <= rx < sw and 0 <= ry < sh and cleaned[ry][rx]:
                                hit = True
                                break
                        if hit:
                            hits += 1
                            q_hits[k // 9] += 1
                    cov = hits / 36.0
                    if cov < 0.78 or any(q / 9.0 < 0.65 for q in q_hits):
                        continue
                    out_hits = sum(
                        1 for ca, sa in trig
                        if cleaned[max(0, min(sh - 1, cy + int(round((r + 5) * sa))))][max(0, min(sw - 1, cx + int(round((r + 5) * ca))))]
                    )
                    rows_in = [cleaned[y][cx - r + 2 : cx + r - 2] for y in range(cy - r + 2, cy + r - 2)]
                    if not rows_in or not rows_in[0]:
                        continue
                    row_w = len(rows_in[0])
                    row_means = [r_b.count(1) / row_w for r_b in rows_in]
                    interior = sum(row_means) / len(row_means)
                    conf = _score_ring(cov, out_hits / 36.0, interior, max(row_means))
                    if conf is None:
                        continue
                    box = (
                        max(0, int(round((cx - r - 2) / scale))),
                        max(0, int(round((cy - r - 2) / scale))),
                        min(full_w, int(round((cx + r + 2) / scale))),
                        min(full_h, int(round((cy + r + 2) / scale))),
                    )
                    raw_cands.append((box, round(interior, 4), round(conf, 4)))

    raw_cands.sort(key=lambda item: item[2], reverse=True)
    kept: list[Any] = []
    for box, ratio, conf in raw_cands:
        if any(_iou(box, ex) >= 0.25 for ex in exclude_boxes):
            continue
        if any(_iou(box, prev.bbox) >= 0.30 for prev in kept):
            continue
        kept.append(seal_cls(bbox=box, chromatic_ratio=ratio, confidence=conf))
        if len(kept) >= max_seals:
            break
    return tuple(kept)
