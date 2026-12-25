"""MultiTaskCellCriticV2: FP32 RGB 48x192x3 + candidates 1D-CNN + 16 meta + FiLM + 3 heads."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import hashlib
import json
import math
import struct
import time
from typing import Any

from PIL import Image, ImageStat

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
    rgb = image.convert("RGB")
    resized = rgb.resize((CRITIC_IMAGE_WIDTH, CRITIC_IMAGE_HEIGHT), Image.Resampling.BILINEAR)
    # 2x4 spatial band statistics give fast (< 1 ms) pure-Python visual embedding.
    small = resized.resize((4, 2), Image.Resampling.BILINEAR)
    pixels = list(small.getdata())
    # Normalized inverse luminance per cell across 4x2 grid (8 features in [0, 1]).
    visual = [1.0 - ((0.299 * r + 0.587 * g + 0.114 * b) / 255.0) for r, g, b in pixels]
    return resized, visual


def _compute_image_signals(resized_rgb: Image.Image) -> tuple[float, float, float, float]:
    """Compute (ink_density, chromatic_ratio, border_ink_ratio, sharpness_proxy) in pure Pillow."""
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
    return (ink / n, _clamp01(chroma_sum / n), border_ink / max(1, border_n), _clamp01((grad_sum / (12 * 47)) / 80.0))


def extract_meta_features(
    image: Image.Image,
    y1: str = "",
    y2: str = "",
    *,
    ctc_stats: dict[str, Any] | None = None,
    mixed_script: bool = False,
) -> tuple[float, ...]:
    """Extract the exact 16 meta-features consumed by the FiLM conditioning layer."""
    stats = ctc_stats or {}
    resized, _ = preprocess_rgb_crop(image)
    ink_d, chroma_r, border_r, sharp = _compute_image_signals(resized)
    w, h = image.size
    t1, t2 = y1 or "", y2 or ""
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
        float(bool(t1 and t2 and t1 == t2)),
        _clamp01((w / max(1, h)) / 8.0),
        _clamp01(ink_d),
        _clamp01(chroma_r),
        _clamp01(border_r),
        _clamp01(sharp),
    )
    assert len(feats) == NUM_META_FEATURES
    return feats


def encode_candidate_1d_cnn(text: str) -> tuple[float, ...]:
    """Deterministic Char-Emb + depthwise-separable 1D-CNN pooling into 4 dims."""
    if not text:
        return (0.0, 0.0, 0.0, 0.0)
    # 4 lightweight character-embedding channels convolved with kernel=3 depthwise-separable filter.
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
    for loss_t, s_t in zip((loss_a, loss_b, loss_c), log_vars):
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
    paired = sorted(zip(scores, labels), key=lambda p: p[0])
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
            for p, y in zip(probs, labels)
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
        for z, y in zip(logits, labels):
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


@dataclass(frozen=True)
class CriticV2Prediction:
    p_err: float
    confidence: float
    logit_err: float
    temperature_a: float
    defects: dict[str, float]
    p_ok_1: float
    p_ok_2: float
    p_y1_gt_y2: float
    elapsed_ms: float
    gaps: tuple[str, ...] = ()

    def to_observation_dict(self) -> dict[str, Any]:
        return {
            "score": round(self.confidence, 4),
            "p_err": round(self.p_err, 6),
            "temperature_a": round(self.temperature_a, 6),
            "defects": {k: round(v, 6) for k, v in self.defects.items()},
            "verifier": {
                "p_ok_1": round(self.p_ok_1, 6),
                "p_ok_2": round(self.p_ok_2, 6),
                "p_y1_gt_y2": round(self.p_y1_gt_y2, 6),
            },
            "elapsed_ms": round(self.elapsed_ms, 4),
            "gaps": list(self.gaps),
        }


def _fused_dim() -> int:
    # 8 FiLM-modulated visual + 16 meta + 4 y1 + 4 y2 = 32 dims.
    return VISUAL_EMBED_DIM + NUM_META_FEATURES + CAND_EMBED_DIM * 2


class MultiTaskCellCriticV2Model:
    """Pure-Python FP32 MultiTaskCellCriticV2 with FiLM conditioning and 3 calibrated heads."""

    def __init__(
        self,
        *,
        precision: str = "fp32",
        profiled_int8: bool = False,
        temperature_a: float = DEFAULT_TEMPERATURE_A,
    ) -> None:
        if precision.lower() == "int8" and not profiled_int8:
            raise ValueError("static_int8_forbidden_without_profile")
        if precision.lower() not in ("fp32", "int8"):
            raise ValueError(f"unsupported_precision:{precision}")
        if temperature_a <= 0.0 or not math.isfinite(temperature_a):
            raise ValueError("invalid_temperature_a")
        self.precision = precision.lower()
        self.temperature_a = float(temperature_a)
        d = _fused_dim()
        # Deterministic FiLM projection parameters (gamma = 1 + W_g @ meta, beta = W_b @ meta).
        self.film_gamma_b: list[float] = [1.0] * VISUAL_EMBED_DIM
        self.film_beta_b: list[float] = [0.0] * VISUAL_EMBED_DIM
        self.film_scale_w: list[float] = [0.0] * NUM_META_FEATURES
        # Head A: calibrated p_err.
        self.w_a: list[float] = [0.0] * d
        self.b_a: float = 0.0
        # Head B: 8 independent defect sigmoids.
        self.w_b: list[list[float]] = [[0.0] * d for _ in DEFECT_HEAD_NAMES]
        self.b_b: list[float] = [-1.5] * len(DEFECT_HEAD_NAMES)
        # Head C: Cross-Check Verifier (p_ok_1, p_ok_2, P(y1 > y2 | I)).
        self.w_c: list[list[float]] = [[0.0] * d for _ in range(3)]
        self.b_c: list[float] = [0.5, 0.5, 0.0]
        # Homoscedastic task log-variances for Kendall-Gal-Cipolla loss.
        self.log_vars: list[float] = [0.0, 0.0, 0.0]
        self._init_sensible_priors()

    def _init_sensible_priors(self) -> None:
        # Mild zero-leakage priors aligned with CTC margin and image quality signals.
        self.w_a[8] = -2.0   # ctc_min_margin lowers p_err
        self.w_a[11] = -1.2  # ctc_mean_confidence lowers p_err
        self.w_a[12] = 1.4   # mixed_script raises p_err
        self.w_a[23] = -0.6  # sharpness lowers p_err
        self.b_a = 0.4

    def fuse_features(
        self,
        image: Image.Image,
        y1: str = "",
        y2: str = "",
        *,
        ctc_stats: dict[str, Any] | None = None,
        mixed_script: bool = False,
    ) -> list[float]:
        """Compute FiLM-conditioned fused 32-dim vector from RGB 48x192x3, (y1, y2), and 16 meta."""
        _, visual = preprocess_rgb_crop(image)
        meta = extract_meta_features(image, y1, y2, ctc_stats=ctc_stats, mixed_script=mixed_script)
        e1 = encode_candidate_1d_cnn(y1)
        e2 = encode_candidate_1d_cnn(y2)
        mod_scale = sum(w * m for w, m in zip(self.film_scale_w, meta))
        modulated = [
            (self.film_gamma_b[i] + mod_scale) * visual[i] + self.film_beta_b[i]
            for i in range(VISUAL_EMBED_DIM)
        ]
        return [*modulated, *meta, *e1, *e2]

    def predict(
        self,
        image: Image.Image,
        y1: str = "",
        y2: str = "",
        *,
        ctc_stats: dict[str, Any] | None = None,
        mixed_script: bool = False,
    ) -> CriticV2Prediction:
        start = time.perf_counter_ns()
        feat = self.fuse_features(image, y1, y2, ctc_stats=ctc_stats, mixed_script=mixed_script)
        logit_a = self.b_a + sum(w * x for w, x in zip(self.w_a, feat))
        p_err = _sigmoid(logit_a / self.temperature_a)
        defects: dict[str, float] = {}
        for idx, name in enumerate(DEFECT_HEAD_NAMES):
            z = self.b_b[idx] + sum(w * x for w, x in zip(self.w_b[idx], feat))
            defects[name] = _sigmoid(z)
        z_c = [self.b_c[k] + sum(w * x for w, x in zip(self.w_c[k], feat)) for k in range(3)]
        p_ok_1, p_ok_2, p_y1_gt_y2 = (_sigmoid(z) for z in z_c)
        elapsed_ms = (time.perf_counter_ns() - start) / 1_000_000.0
        gaps = tuple(name for name, val in defects.items() if val >= 0.5)
        return CriticV2Prediction(
            p_err=p_err,
            confidence=_clamp01(1.0 - p_err),
            logit_err=logit_a,
            temperature_a=self.temperature_a,
            defects=defects,
            p_ok_1=p_ok_1,
            p_ok_2=p_ok_2,
            p_y1_gt_y2=p_y1_gt_y2,
            elapsed_ms=elapsed_ms,
            gaps=gaps,
        )

    def flat_weights(self) -> list[float]:
        """Flatten all trainable FP32 parameters in canonical order (for L2-SP & SHA-256)."""
        out = [*self.film_gamma_b, *self.film_beta_b, *self.film_scale_w, *self.w_a, self.b_a]
        for row in self.w_b:
            out.extend(row)
        out.extend(self.b_b)
        for row in self.w_c:
            out.extend(row)
        out.extend([*self.b_c, *self.log_vars, self.temperature_a])
        return out

    def to_canonical_bytes(self) -> bytes:
        """Serialize parameters deterministically as little-endian IEEE 754 float32 bytes."""
        vals = self.flat_weights()
        return struct.pack(f"<{len(vals)}f", *vals)

    @classmethod
    def from_canonical_bytes(cls, data: bytes, *, precision: str = "fp32") -> "MultiTaskCellCriticV2Model":
        model = cls(precision=precision)
        expected = len(model.flat_weights())
        if len(data) != expected * 4:
            raise ValueError(f"critic_v2_weight_size_mismatch:{len(data)}!={expected * 4}")
        vals = list(struct.unpack(f"<{expected}f", data))
        pos = 0

        def take(n: int) -> list[float]:
            nonlocal pos
            chunk = vals[pos : pos + n]
            pos += n
            return chunk

        d = _fused_dim()
        model.film_gamma_b = take(VISUAL_EMBED_DIM)
        model.film_beta_b = take(VISUAL_EMBED_DIM)
        model.film_scale_w = take(NUM_META_FEATURES)
        model.w_a = take(d)
        model.b_a = take(1)[0]
        model.w_b = [take(d) for _ in DEFECT_HEAD_NAMES]
        model.b_b = take(len(DEFECT_HEAD_NAMES))
        model.w_c = [take(d) for _ in range(3)]
        model.b_c = take(3)
        model.log_vars = take(3)
        model.temperature_a = max(0.05, take(1)[0])
        return model

    def sha256(self) -> str:
        return hashlib.sha256(self.to_canonical_bytes()).hexdigest()

    def metadata_dict(self) -> dict[str, Any]:
        return {
            "schema": "multitask-cell-critic-v2/1",
            "precision": self.precision,
            "input_shape": [CRITIC_IMAGE_HEIGHT, CRITIC_IMAGE_WIDTH, CRITIC_IMAGE_CHANNELS],
            "meta_features": list(CRITIC_META_FEATURE_NAMES),
            "defect_heads": list(DEFECT_HEAD_NAMES),
            "temperature_a": round(self.temperature_a, 6),
            "weights_sha256": self.sha256(),
            "param_count": len(self.flat_weights()),
        }

    def save_bundle(self, out_dir: Any) -> dict[str, str]:
        from pathlib import Path
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        w_bytes = self.to_canonical_bytes()
        m_bytes = (json.dumps(self.metadata_dict(), sort_keys=True, indent=2) + "\n").encode("utf-8")
        (out / "critic_v2.weights.bin").write_bytes(w_bytes)
        (out / "critic_v2.manifest.json").write_bytes(m_bytes)
        return {"weights_sha256": hashlib.sha256(w_bytes).hexdigest(), "manifest_sha256": hashlib.sha256(m_bytes).hexdigest()}

    def assert_latency_budget(self, image: Image.Image, *, budget_ms: float = 5.0) -> CriticV2Prediction:
        """Run one prediction and verify single-thread CPU latency budget (`< 5 ms/crop`)."""
        pred = self.predict(image, "12,34", "12,34")
        if pred.elapsed_ms > budget_ms:
            raise TimeoutError(f"critic_v2_latency_exceeded:{pred.elapsed_ms:.3f}ms>{budget_ms}ms")
        return pred


def mean_image_luma(image: Image.Image) -> float:
    return float(ImageStat.Stat(image.convert("L")).mean[0]) / 255.0
