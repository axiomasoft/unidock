"""MultiTaskCellCriticV2: FP32 RGB 48x192x3 + candidates 1D-CNN + 16 meta + FiLM + 3 heads."""

from __future__ import annotations

import hashlib
import json
import math
import struct
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from PIL import Image

from adapters.ocr.engines.critic_v2_features import (
    CAND_EMBED_DIM,
    CRITIC_IMAGE_CHANNELS,
    CRITIC_IMAGE_HEIGHT,
    CRITIC_IMAGE_WIDTH,
    CRITIC_META_FEATURE_NAMES,
    DEFAULT_TEMPERATURE_A,
    DEFECT_HEAD_NAMES,
    NUM_META_FEATURES,
    VISUAL_EMBED_DIM,
    _clamp01,
    _compute_image_signals,
    _sigmoid,
    compute_auroc,
    compute_ece,
    encode_candidate_1d_cnn,
    extract_meta_features,
    fit_temperature_a,
    focal_bce_loss,
    kendall_gal_cipolla_loss,
    mean_image_luma,
    preprocess_rgb_crop,
)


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
        self.film_gamma_b: list[float] = [1.0] * VISUAL_EMBED_DIM
        self.film_beta_b: list[float] = [0.0] * VISUAL_EMBED_DIM
        self.film_scale_w: list[float] = [0.0] * NUM_META_FEATURES
        self.w_a: list[float] = [0.0] * d
        self.b_a: float = 0.0
        self.w_b: list[list[float]] = [[0.0] * d for _ in DEFECT_HEAD_NAMES]
        self.b_b: list[float] = [-1.5] * len(DEFECT_HEAD_NAMES)
        self.w_c: list[list[float]] = [[0.0] * d for _ in range(3)]
        self.b_c: list[float] = [0.5, 0.5, 0.0]
        self.log_vars: list[float] = [0.0, 0.0, 0.0]
        self._init_sensible_priors()

    def _init_sensible_priors(self) -> None:
        self.w_a[8] = -2.0
        self.w_a[11] = -1.2
        self.w_a[12] = 1.4
        self.w_a[23] = -0.6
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
        resized, visual = preprocess_rgb_crop(image)
        meta = extract_meta_features(image, y1, y2, ctc_stats=ctc_stats, mixed_script=mixed_script, resized_rgb=resized)
        e1 = encode_candidate_1d_cnn(y1)
        e2 = encode_candidate_1d_cnn(y2)
        mod_scale = sum(w * m for w, m in zip(self.film_scale_w, meta, strict=False))
        modulated = [
            (self.film_gamma_b[i] + mod_scale) * visual[i] + self.film_beta_b[i] for i in range(VISUAL_EMBED_DIM)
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
        logit_a = self.b_a + sum(w * x for w, x in zip(self.w_a, feat, strict=False))
        p_err = _sigmoid(logit_a / self.temperature_a)
        defects: dict[str, float] = {}
        for idx, name in enumerate(DEFECT_HEAD_NAMES):
            z = self.b_b[idx] + sum(w * x for w, x in zip(self.w_b[idx], feat, strict=False))
            defects[name] = _sigmoid(z)
        z_c = [self.b_c[k] + sum(w * x for w, x in zip(self.w_c[k], feat, strict=False)) for k in range(3)]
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
    def from_canonical_bytes(cls, data: bytes, *, precision: str = "fp32") -> MultiTaskCellCriticV2Model:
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
        return {
            "weights_sha256": hashlib.sha256(w_bytes).hexdigest(),
            "manifest_sha256": hashlib.sha256(m_bytes).hexdigest(),
        }

    def assert_latency_budget(self, image: Image.Image, *, budget_ms: float = 5.0) -> CriticV2Prediction:
        """Run one prediction and verify single-thread CPU latency budget (`< 5 ms/crop`)."""
        pred = self.predict(image, "12,34", "12,34")
        if pred.elapsed_ms > budget_ms:
            raise TimeoutError(f"critic_v2_latency_exceeded:{pred.elapsed_ms:.3f}ms>{budget_ms}ms")
        return pred


__all__ = [
    "CAND_EMBED_DIM",
    "CRITIC_IMAGE_CHANNELS",
    "CRITIC_IMAGE_HEIGHT",
    "CRITIC_IMAGE_WIDTH",
    "CRITIC_META_FEATURE_NAMES",
    "DEFAULT_TEMPERATURE_A",
    "DEFECT_HEAD_NAMES",
    "NUM_META_FEATURES",
    "VISUAL_EMBED_DIM",
    "CriticV2Prediction",
    "MultiTaskCellCriticV2Model",
    "_clamp01",
    "_compute_image_signals",
    "_sigmoid",
    "compute_auroc",
    "compute_ece",
    "encode_candidate_1d_cnn",
    "extract_meta_features",
    "fit_temperature_a",
    "focal_bce_loss",
    "kendall_gal_cipolla_loss",
    "mean_image_luma",
    "preprocess_rgb_crop",
]
