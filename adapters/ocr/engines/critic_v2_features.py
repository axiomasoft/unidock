"""Feature extraction, losses, and calibration metrics for MultiTaskCellCriticV2."""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from PIL import Image

CRITIC_IMAGE_HEIGHT = 48
CRITIC_IMAGE_WIDTH = 192
CRITIC_IMAGE_CHANNELS = 3
NUM_META_FEATURES = 16
VISUAL_EMBED_DIM = 8
CAND_EMBED_DIM = 4
DEFAULT_TEMPERATURE_A = 1.0

DEFECT_HEAD_NAMES: tuple[str, ...] = (
    "comma_vs_dot",
    "missing_minus",
    "stamp_occlusion",
    "grid_intersection",
    "merged_glyphs",
    "unit_confusion",
    "decimal_risk",
    "blur",
)

CRITIC_META_FEATURE_NAMES: tuple[str, ...] = (
    "ctc_min_margin",
    "ctc_mean_margin",
    "ctc_mean_entropy",
    "ctc_mean_confidence",
    "mixed_script",
    "has_comma",
    "has_dot",
    "has_minus",
    "digit_ratio",
    "len_ratio_y1_y2",
    "candidates_agree",
    "aspect_ratio",
    "ink_density",
    "chromatic_ratio",
    "border_ink_ratio",
    "sharpness_proxy",
)


def _sigmoid(z: float) -> float:
    if z >= 35.0:
        return 1.0
    if z <= -35.0:
        return 0.0
    return 1.0 / (1.0 + math.exp(-z))


def _clamp01(x: float) -> float:
    return max(0.0, min(1.0, x))


def preprocess_rgb_crop(image: Image.Image) -> tuple[Image.Image, list[float]]:
    """Resize crop to RGB `(48, 192, 3)` and extract lightweight 8-dim PP-LCNet-style summary."""
    from PIL import Image

    rgb = image.convert("RGB")
    resized = rgb.resize((CRITIC_IMAGE_WIDTH, CRITIC_IMAGE_HEIGHT), Image.Resampling.BILINEAR)
    small = resized.resize((4, 2), Image.Resampling.BILINEAR)
    pixels = list(small.getdata())
    visual = [1.0 - ((0.299 * r + 0.587 * g + 0.114 * b) / 255.0) for r, g, b in pixels]
    return resized, visual


def _compute_image_signals(resized_rgb: Image.Image) -> tuple[float, float, float, float]:
    """Compute (ink_density, chromatic_ratio, border_ink_ratio, sharpness_proxy) in pure Pillow."""
    from PIL import Image

    data = list(resized_rgb.resize((48, 12), Image.Resampling.BILINEAR).getdata())
    n = len(data) or 1
    ink = border_ink = border_n = 0
    chroma_sum = 0.0
    lum: list[float] = []
    for idx, (r, g, b) in enumerate(data):
        y = 0.299 * r + 0.587 * g + 0.114 * b
        lum.append(y)
        is_dark = y < 180.0
        ink += int(is_dark)
        row, col = divmod(idx, 48)
        if row in (0, 11) or col in (0, 47):
            border_n += 1
            border_ink += int(is_dark)
        chroma_sum += (max(r, g, b) - min(r, g, b)) / 255.0
    grad_sum = sum(abs(lum[r * 48 + c + 1] - lum[r * 48 + c]) for r in range(12) for c in range(47))
    return (
        ink / n,
        _clamp01(chroma_sum / n),
        border_ink / max(1, border_n),
        _clamp01((grad_sum / (12 * 47)) / 80.0),
    )


def extract_meta_features(
    image: Image.Image,
    y1: str = "",
    y2: str = "",
    *,
    ctc_stats: dict[str, Any] | None = None,
    mixed_script: bool = False,
    resized_rgb: Image.Image | None = None,
) -> tuple[float, ...]:
    """Extract the exact 16 meta-features consumed by the FiLM conditioning layer."""
    stats = ctc_stats or {}
    resized = resized_rgb if resized_rgb is not None else preprocess_rgb_crop(image)[0]
    ink_d, chroma_r, border_r, sharp = _compute_image_signals(resized)
    w, h = image.size
    t1, t2 = y1 or "", y2 or ""
    n1 = " ".join(t1.strip().casefold().split())
    n2 = " ".join(t2.strip().casefold().split())
    l1, l2 = len(t1), len(t2)
    feats = (
        _clamp01(float(stats.get("min_margin", 0.5))),
        _clamp01(float(stats.get("mean_margin", 0.6))),
        _clamp01(float(stats.get("mean_entropy", 0.2)) / 4.0),
        _clamp01(float(stats.get("mean_confidence", 0.8))),
        float(bool(mixed_script)),
        float("," in t1),
        float("." in t1),
        float("-" in t1 or "−" in t1),
        _clamp01(sum(ch.isdigit() for ch in t1) / max(1, l1)),
        _clamp01(min(l1, l2) / max(1, max(l1, l2)) if (l1 or l2) else 1.0),
        float(bool(n1 and n2 and n1 == n2)),
        _clamp01((w / max(1, h)) / 8.0),
        _clamp01(ink_d),
        _clamp01(chroma_r),
        _clamp01(border_r),
        _clamp01(sharp),
    )
    if len(feats) != NUM_META_FEATURES:
        raise ValueError(f"meta_feature_count_mismatch:{len(feats)}!={NUM_META_FEATURES}")
    return feats


def encode_candidate_1d_cnn(text: str) -> tuple[float, ...]:
    """Deterministic Char-Emb + depthwise-separable 1D-CNN pooling into 4 dims."""
    if not text:
        return (0.0, 0.0, 0.0, 0.0)
    ch_digit: list[float] = []
    ch_punct: list[float] = []
    ch_cyr: list[float] = []
    ch_other: list[float] = []
    for ch in text[:64]:
        low = ch.lower()
        ch_digit.append(1.0 if ch.isdigit() else 0.0)
        ch_punct.append(1.0 if ch in ",.-−–—×²³№∅%±°" else 0.0)
        ch_cyr.append(1.0 if (("а" <= low <= "я") or low == "ё") else 0.0)
        ch_other.append(1.0 if not (ch.isdigit() or ("а" <= low <= "я") or low == "ё" or ch == " ") else 0.0)

    def _dw_pool(seq: list[float]) -> float:
        if len(seq) == 1:
            return seq[0]
        acc = 0.0
        for i in range(len(seq)):
            left = seq[i - 1] if i > 0 else 0.0
            mid = seq[i]
            right = seq[i + 1] if i + 1 < len(seq) else 0.0
            acc += 0.25 * left + 0.5 * mid + 0.25 * right
        return _clamp01(acc / len(seq))

    return (_dw_pool(ch_digit), _dw_pool(ch_punct), _dw_pool(ch_cyr), _dw_pool(ch_other))


def focal_bce_loss(prob: float, target: float, *, gamma: float = 2.0) -> float:
    """Binary cross-entropy with focal weighting `(1 - p_t)^gamma`."""
    p = max(1e-7, min(1.0 - 1e-7, float(prob)))
    y = 1.0 if target >= 0.5 else 0.0
    p_t = p if y == 1.0 else (1.0 - p)
    return -((1.0 - p_t) ** gamma) * math.log(p_t)


def kendall_gal_cipolla_loss(
    loss_a: float,
    loss_b: float,
    loss_c: float,
    log_vars: Sequence[float] = (0.0, 0.0, 0.0),
) -> float:
    """Homoscedastic uncertainty multi-task weighting (Kendall, Gal & Cipolla)."""
    if len(log_vars) != 3:
        raise ValueError("expected_3_log_vars")
    total = 0.0
    for loss_t, s_t in zip((loss_a, loss_b, loss_c), log_vars, strict=False):
        s_clamped = max(-10.0, min(10.0, float(s_t)))
        total += 0.5 * math.exp(-s_clamped) * float(loss_t) + 0.5 * s_clamped
    return total


def compute_auroc(scores: Sequence[float], labels: Sequence[int]) -> float:
    """Exact rank-based AUROC (handles ties by average rank)."""
    if len(scores) != len(labels) or not scores:
        raise ValueError("invalid_auroc_inputs")
    n_pos = sum(1 for y in labels if y == 1)
    n_neg = len(labels) - n_pos
    if n_pos == 0 or n_neg == 0:
        return 0.5
    paired = sorted(zip(scores, labels, strict=False), key=lambda p: p[0])
    rank_sum = 0.0
    i = 0
    while i < len(paired):
        j = i
        while j + 1 < len(paired) and paired[j + 1][0] == paired[i][0]:
            j += 1
        avg_rank = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            if paired[k][1] == 1:
                rank_sum += avg_rank
        i = j + 1
    return (rank_sum - (n_pos * (n_pos + 1) / 2.0)) / (n_pos * n_neg)


def compute_ece(probs: Sequence[float], labels: Sequence[int], *, n_bins: int = 10) -> float:
    """Expected Calibration Error across equal-width probability bins."""
    if len(probs) != len(labels) or not probs:
        raise ValueError("invalid_ece_inputs")
    n = len(probs)
    ece = 0.0
    for b in range(n_bins):
        lo = b / n_bins
        hi = (b + 1) / n_bins
        bucket = [
            (float(p), float(y))
            for p, y in zip(probs, labels, strict=False)
            if (lo <= p < hi) or (b == n_bins - 1 and p == 1.0)
        ]
        if not bucket:
            continue
        avg_p = sum(p for p, _ in bucket) / len(bucket)
        avg_y = sum(y for _, y in bucket) / len(bucket)
        ece += (len(bucket) / n) * abs(avg_p - avg_y)
    return ece


def fit_temperature_a(logits: Sequence[float], labels: Sequence[int]) -> float:
    """Deterministic grid + golden-section search minimizing NLL for temperature `T_A > 0`."""
    if len(logits) != len(labels) or not logits:
        raise ValueError("invalid_calibration_inputs")

    def _nll(temp: float) -> float:
        total = 0.0
        for z, y in zip(logits, labels, strict=False):
            p = max(1e-7, min(1.0 - 1e-7, _sigmoid(z / temp)))
            total += -(y * math.log(p) + (1 - y) * math.log(1.0 - p))
        return total / len(logits)

    best_t = 1.0
    best_loss = _nll(best_t)
    for step in range(1, 51):
        cand = step * 0.1
        loss = _nll(cand)
        if loss < best_loss:
            best_loss = loss
            best_t = cand
    lo = max(0.05, best_t - 0.15)
    hi = best_t + 0.15
    phi = (math.sqrt(5.0) - 1.0) / 2.0
    for _ in range(24):
        c1 = hi - phi * (hi - lo)
        c2 = lo + phi * (hi - lo)
        if _nll(c1) <= _nll(c2):
            hi = c2
        else:
            lo = c1
    return round((lo + hi) / 2.0, 6)


def mean_image_luma(image: Image.Image) -> float:
    from PIL import ImageStat

    return float(ImageStat.Stat(image.convert("L")).mean[0]) / 255.0
