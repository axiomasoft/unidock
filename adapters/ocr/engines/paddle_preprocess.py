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


@dataclass(frozen=True)
class CropLocalizationPolicy:
    """Typed policy for DBNet crop localization, vertical orientation probes, and right-padding."""

    border_pad_px: int = 16
    upscale_min_side: int = 96
    upscale_factor: float = 2.0
    min_box_height_ratio: float = 0.35
    min_box_width_px: int = 8
    min_box_height_px: int = 8
    box_expand_px: int = 2
    min_box_conf: float = 0.45
    vertical_aspect_ratio: float = 2.0
    vertical_max_width_px: int = 80
    row_cluster_factor: float = 0.65
    rec_min_width_px: int = 48
    use_dbnet: bool = True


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


def prepare_rec_tensor(
    image: Any,
    *,
    rec_height: int = 48,
    rec_max_width: int = 1600,
    rec_min_width: int = 48,
) -> Any:
    """Resize preserving aspect ratio and right-pad narrow crops with normalized white (`+1.0`)."""
    import cv2
    import numpy as np

    bgr = _to_bgr_array(image)
    h, w = bgr.shape[:2]
    if h < 1 or w < 1:
        raise ValueError("empty_crop")
    target_w = max(8, min(rec_max_width, int(round(w * (rec_height / float(h))))))
    resized = cv2.resize(bgr, (target_w, rec_height), interpolation=cv2.INTER_LINEAR).astype(np.float32)
    norm = ((resized / 255.0) - 0.5) / 0.5
    if target_w < rec_min_width:
        canvas = np.ones((rec_height, rec_min_width, 3), dtype=np.float32)
        canvas[:, :target_w, :] = norm
        norm = canvas
    return norm.transpose(2, 0, 1)[None, ...]


def candidate_orientations(rgb: Any, policy: CropLocalizationPolicy) -> list[tuple[int, Any]]:
    """Return `(rotation_ccw_deg, image)` probes, checking 90/270 deg for tall narrow strips."""
    w, h = rgb.size
    if h >= w * policy.vertical_aspect_ratio and w <= policy.vertical_max_width_px:
        return [
            (90, rgb.rotate(90, expand=True)),
            (270, rgb.rotate(270, expand=True)),
            (0, rgb),
        ]
    return [(0, rgb)]


def filter_and_order_det_boxes(
    boxes: list[tuple[int, int, int, int]],
    img_w: int,
    img_h: int,
    policy: CropLocalizationPolicy,
) -> list[tuple[int, int, int, int]]:
    """Filter tiny DBNet noise boxes and order surviving boxes top-to-bottom, left-to-right."""
    if not boxes:
        return []
    max_h = max(b[3] - b[1] for b in boxes)
    min_h = max(policy.min_box_height_px, int(max_h * policy.min_box_height_ratio))
    kept = [
        b for b in boxes
        if (b[3] - b[1]) >= min_h and (b[2] - b[0]) >= policy.min_box_width_px
    ]
    if not kept:
        return []
    avg_h = max(8.0, sum(b[3] - b[1] for b in kept) / float(len(kept)))
    row_step = max(1.0, avg_h * policy.row_cluster_factor)
    kept.sort(key=lambda bx: (int(((bx[1] + bx[3]) / 2.0) / row_step), bx[0]))
    pad = max(0, policy.box_expand_px)
    return [
        (max(0, bx[0] - pad), max(0, bx[1] - pad), min(img_w, bx[2] + pad), min(img_h, bx[3] + pad))
        for bx in kept
    ]


__all__ = [
    "CropLocalizationPolicy",
    "MultilineCropPolicy",
    "_detect_line_bands",
    "_to_bgr_array",
    "_to_rgb_pil",
    "_trim_outer_rules_and_pad",
    "candidate_orientations",
    "filter_and_order_det_boxes",
    "prepare_rec_tensor",
    "split_multiline_crop_strips",
]
