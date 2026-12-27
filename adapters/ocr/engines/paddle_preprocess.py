"""Multi-line cell crop preprocessing, border trimming, and RGB/BGR tensor conversion for Paddle ONNX."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class MultilineCropPolicy:
    """Typed policy for splitting tall multi-line table cell crops into single-line strips."""

    min_height_for_split: int = 44
    ink_luma_threshold: int = 210
    row_ink_fraction: float = 0.012
    rule_ink_fraction: float = 0.85
    min_band_height: int = 8
    min_gap_height: int = 2
    pad_px: int = 4
    white_margin_px: int = 4
    max_lines: int = 12


def _to_rgb_pil(image: Any) -> Any:
    from PIL import Image

    if hasattr(image, "convert"):
        return image.convert("RGB")
    import numpy as np

    arr = np.asarray(image, dtype=np.uint8)
    rgb = np.stack([arr, arr, arr], axis=-1) if arr.ndim == 2 else arr[:, :, ::-1]
    return Image.fromarray(rgb, mode="RGB")


def _to_bgr_array(image: Any) -> Any:
    import numpy as np

    if hasattr(image, "convert"):
        rgb = np.asarray(image.convert("RGB"), dtype=np.uint8)
        return rgb[:, :, ::-1].copy()
    arr = np.asarray(image, dtype=np.uint8)
    if arr.ndim == 2:
        return np.stack([arr, arr, arr], axis=-1)
    return arr[:, :, :3].copy()


def _trim_outer_rules_and_pad(rgb: Any, policy: MultilineCropPolicy) -> Any:
    from PIL import ImageOps

    w, h = rgb.size
    if w < 4 or h < 4:
        return ImageOps.expand(rgb, border=policy.white_margin_px, fill=(255, 255, 255))
    thr = policy.ink_luma_threshold
    max_col_ink = int(h * policy.rule_ink_fraction)
    max_row_ink = int(w * policy.rule_ink_fraction)
    try:
        import numpy as np

        dark = np.asarray(rgb.convert("L"), dtype=np.uint8) < thr
        col_counts = dark.sum(axis=0).tolist()
        row_counts = dark.sum(axis=1).tolist()
    except Exception:
        data = rgb.convert("L").tobytes()
        col_counts = [sum(1 for y in range(h) if data[y * w + x] < thr) for x in range(w)]
        row_counts = [sum(1 for x in range(w) if data[y * w + x] < thr) for y in range(h)]
    x0 = next((x for x in range(w) if col_counts[x] <= max_col_ink), 0)
    x1 = next((x + 1 for x in range(w - 1, x0, -1) if col_counts[x] <= max_col_ink), w)
    y0 = next((y for y in range(h) if row_counts[y] <= max_row_ink), 0)
    y1 = next((y + 1 for y in range(h - 1, y0, -1) if row_counts[y] <= max_row_ink), h)
    cropped = rgb.crop((x0, y0, x1, y1)) if (x1 - x0 >= 4 and y1 - y0 >= 4) else rgb
    return ImageOps.expand(cropped, border=policy.white_margin_px, fill=(255, 255, 255))


def _detect_line_bands(gray_bytes: bytes, w: int, h: int, policy: MultilineCropPolicy) -> list[tuple[int, int]]:
    thr = policy.ink_luma_threshold
    max_col_ink = int(h * policy.rule_ink_fraction)
    try:
        import numpy as np

        dark = np.frombuffer(gray_bytes, dtype=np.uint8).reshape(h, w) < thr
        content_mask = dark.sum(axis=0) <= max_col_ink
        if not bool(content_mask.any()):
            return []
        ratios = dark[:, content_mask].mean(axis=1)
        active = ((ratios >= policy.row_ink_fraction) & (ratios <= policy.rule_ink_fraction)).tolist()
    except Exception:
        content_cols = [x for x in range(w) if sum(1 for y in range(h) if gray_bytes[y * w + x] < thr) <= max_col_ink]
        if not content_cols:
            return []
        cw = float(len(content_cols))
        active = [
            policy.row_ink_fraction <= (sum(1 for x in content_cols if gray_bytes[y * w + x] < thr) / cw) <= policy.rule_ink_fraction
            for y in range(h)
        ]

    raw: list[tuple[int, int]] = []
    start: int | None = None
    for y, flag in enumerate(active):
        if flag and start is None:
            start = y
        elif not flag and start is not None:
            raw.append((start, y))
            start = None
    if start is not None:
        raw.append((start, h))
    merged: list[tuple[int, int]] = []
    for y0, y1 in raw:
        if merged and (y0 - merged[-1][1]) < policy.min_gap_height:
            merged[-1] = (merged[-1][0], y1)
        else:
            merged.append((y0, y1))
    return [(y0, y1) for y0, y1 in merged if (y1 - y0) >= policy.min_band_height]


def split_multiline_crop_strips(image: Any, policy: MultilineCropPolicy | None = None) -> list[Any]:
    """Split a tall multi-line RGB crop into padded single-line RGB PIL strips top-to-bottom."""
    pol = policy or MultilineCropPolicy()
    rgb = _to_rgb_pil(image)
    w, h = rgb.size
    if h < pol.min_height_for_split or w < 4:
        return [_trim_outer_rules_and_pad(rgb, pol)]
    bands = _detect_line_bands(rgb.convert("L").tobytes(), w, h, pol)
    if len(bands) <= 1 or len(bands) > pol.max_lines:
        return [_trim_outer_rules_and_pad(rgb, pol)]
    strips: list[Any] = []
    for y0, y1 in bands:
        top = max(0, y0 - pol.pad_px)
        bot = min(h, y1 + pol.pad_px)
        strips.append(_trim_outer_rules_and_pad(rgb.crop((0, top, w, bot)), pol))
    return strips


__all__ = [
    "MultilineCropPolicy",
    "_detect_line_bands",
    "_to_bgr_array",
    "_to_rgb_pil",
    "_trim_outer_rules_and_pad",
    "split_multiline_crop_strips",
]
