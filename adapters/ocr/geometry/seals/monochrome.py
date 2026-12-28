"""Geometric detector for monochrome circular stamps (layered atop chromatic seals)."""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any

from PIL import Image

from adapters.common.bbox import box_iou as _iou
from adapters.ocr.contracts.page import SealCandidate
from adapters.ocr.geometry.config import SealPolicy


def _strip_long_lines_mask(dark: list[bytearray], w: int, h: int, min_len: int = 35) -> list[bytearray]:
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


def _score_ring(cov: float, out_d: float, interior: float, row_stripe: float, *, cov_min: float) -> float | None:
    if cov < cov_min or not (0.03 <= interior < 0.38) or row_stripe > 0.72:
        return None
    contrast = (cov * 0.55) / max(0.04, out_d)
    return min(0.96, 0.55 + 0.40 * cov) if contrast >= 2.2 else None


def _detect_rings_numpy(
    np: Any,
    ink_arr: Any,
    min_r: int,
    max_r: int,
    scale: float,
    full_w: int,
    full_h: int,
    policy: SealPolicy,
) -> list[tuple[tuple[int, int, int, int], float, float]]:
    h, w = ink_arr.shape
    angles = np.linspace(0.0, 2.0 * math.pi, 36, endpoint=False)
    cos_a, sin_a = np.cos(angles), np.sin(angles)
    cands: list[tuple[tuple[int, int, int, int], float, float]] = []
    for r in range(min_r, max_r + 1, max(2, (max_r - min_r) // 7)):
        dx_out = np.round((r + 5) * cos_a).astype(np.int32)
        dy_out = np.round((r + 5) * sin_a).astype(np.int32)
        ys = np.arange(r + 5, h - r - 5, 5)
        xs = np.arange(r + 5, w - r - 5, 5)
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
        for idx in np.nonzero(cov >= policy.mono_ring_cov_min)[0]:
            hits36 = ring_hits[idx]
            if any(hits36[q * 9 : (q + 1) * 9].mean() < policy.mono_quadrant_cov_min for q in range(4)):
                continue
            cx, cy = int(gx_f[idx]), int(gy_f[idx])
            out_d = float(ink_arr[np.clip(cy + dy_out, 0, h - 1), np.clip(cx + dx_out, 0, w - 1)].mean())
            sub = ink_arr[max(0, cy - r + 2) : min(h, cy + r - 2), max(0, cx - r + 2) : min(w, cx + r - 2)]
            if sub.size == 0:
                continue
            interior = float(sub.mean())
            conf = _score_ring(
                float(cov[idx]), out_d, interior, float(sub.mean(axis=1).max()), cov_min=policy.mono_ring_cov_min
            )
            if conf is not None:
                box = (
                    max(0, int(round((cx - r - 2) / scale))),
                    max(0, int(round((cy - r - 2) / scale))),
                    min(full_w, int(round((cx + r + 2) / scale))),
                    min(full_h, int(round((cy + r + 2) / scale))),
                )
                cands.append((box, round(interior, 4), round(conf, 4)))
    return cands


def _detect_rings_py(
    cleaned: list[bytearray],
    sw: int,
    sh: int,
    min_r: int,
    max_r: int,
    scale: float,
    full_w: int,
    full_h: int,
    policy: SealPolicy,
) -> list[tuple[tuple[int, int, int, int], float, float]]:
    trig = [(math.cos(2.0 * math.pi * k / 36.0), math.sin(2.0 * math.pi * k / 36.0)) for k in range(36)]
    cands: list[tuple[tuple[int, int, int, int], float, float]] = []
    for r in range(min_r, max_r + 1, max(2, (max_r - min_r) // 7)):
        for cy in range(r + 5, sh - r - 5, 5):
            for cx in range(r + 5, sw - r - 5, 5):
                hits = 0
                q_hits = [0, 0, 0, 0]
                for k, (ca, sa) in enumerate(trig):
                    if any(
                        0 <= cx + int(round((r + dr) * ca)) < sw
                        and 0 <= cy + int(round((r + dr) * sa)) < sh
                        and cleaned[cy + int(round((r + dr) * sa))][cx + int(round((r + dr) * ca))]
                        for dr in (-1, 0, 1)
                    ):
                        hits += 1
                        q_hits[k // 9] += 1
                cov = hits / 36.0
                if cov < policy.mono_ring_cov_min or any(q / 9.0 < policy.mono_quadrant_cov_min for q in q_hits):
                    continue
                out_hits = sum(
                    1
                    for ca, sa in trig
                    if cleaned[max(0, min(sh - 1, cy + int(round((r + 5) * sa))))][
                        max(0, min(sw - 1, cx + int(round((r + 5) * ca))))
                    ]
                )
                rows_in = [cleaned[y][cx - r + 2 : cx + r - 2] for y in range(cy - r + 2, cy + r - 2)]
                if not rows_in or not rows_in[0]:
                    continue
                row_means = [rb.count(1) / len(rows_in[0]) for rb in rows_in]
                interior = sum(row_means) / len(row_means)
                conf = _score_ring(cov, out_hits / 36.0, interior, max(row_means), cov_min=policy.mono_ring_cov_min)
                if conf is not None:
                    box = (
                        max(0, int(round((cx - r - 2) / scale))),
                        max(0, int(round((cy - r - 2) / scale))),
                        min(full_w, int(round((cx + r + 2) / scale))),
                        min(full_h, int(round((cy + r + 2) / scale))),
                    )
                    cands.append((box, round(interior, 4), round(conf, 4)))
    return cands


_DEFAULT_SEAL_POLICY = SealPolicy()


def detect_monochrome_circular_seals(
    gray: Image.Image,
    *,
    exclude_boxes: Sequence[tuple[int, int, int, int]] = (),
    seal_cls: Any = None,
    max_seals: int | None = None,
    policy: SealPolicy = _DEFAULT_SEAL_POLICY,
) -> tuple[Any, ...]:
    """Detect monochrome circular stamps on full-resolution pages."""
    full_w, full_h = gray.size
    if min(full_w, full_h) < policy.min_full_page_dim:
        return ()
    cls_to_use = seal_cls or SealCandidate
    limit = policy.mono_max_seals if max_seals is None else max_seals
    scale = policy.mono_max_dim / float(max(full_w, full_h))
    sw, sh = max(32, int(round(full_w * scale))), max(32, int(round(full_h * scale)))
    raw = gray.convert("L").resize((sw, sh), Image.Resampling.BOX).tobytes()
    dark = [bytearray(1 if raw[y * sw + x] < policy.mono_dark_thresh else 0 for x in range(sw)) for y in range(sh)]
    cleaned = _strip_long_lines_mask(dark, sw, sh, min_len=policy.mono_min_line_len)
    min_r = max(16, int(round(0.055 * min(sw, sh))))
    max_r = max(min_r + 2, int(round(0.115 * min(sw, sh))))
    try:
        import numpy as np

        raw_cands = _detect_rings_numpy(
            np, np.array(cleaned, dtype=np.bool_), min_r, max_r, scale, full_w, full_h, policy
        )
    except Exception:
        raw_cands = _detect_rings_py(cleaned, sw, sh, min_r, max_r, scale, full_w, full_h, policy)
    raw_cands.sort(key=lambda item: item[2], reverse=True)
    kept: list[Any] = []
    for box, ratio, conf in raw_cands:
        if any(_iou(box, ex) >= 0.25 for ex in exclude_boxes) or any(_iou(box, prev.bbox) >= 0.30 for prev in kept):
            continue
        kept.append(cls_to_use(bbox=box, chromatic_ratio=ratio, confidence=conf))
        if len(kept) >= limit:
            break
    return tuple(kept)


__all__ = ["detect_monochrome_circular_seals"]
