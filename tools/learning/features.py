"""Feature extractors for MultiTaskCellCriticV2 (RGB 48x192x3 + candidates + 16 meta)."""

from __future__ import annotations

from typing import Any

from adapters.ocr.engines.critic_v2 import (
    CRITIC_IMAGE_CHANNELS,
    CRITIC_IMAGE_HEIGHT,
    CRITIC_IMAGE_WIDTH,
    CRITIC_META_FEATURE_NAMES,
    DEFECT_HEAD_NAMES,
    encode_candidate_1d_cnn,
    extract_meta_features,
    preprocess_rgb_crop,
)


def critic_v2_features(
    image: Any,
    y1: str = "",
    y2: str = "",
    *,
    ctc_stats: dict[str, Any] | None = None,
    mixed_script: bool = False,
) -> dict[str, Any]:
    """Extract RGB 48x192x3 visual summary, 16 FiLM meta-features, and (y1, y2) 1D-CNN tokens."""
    resized, visual = preprocess_rgb_crop(image)
    meta = extract_meta_features(image, y1, y2, ctc_stats=ctc_stats, mixed_script=mixed_script)
    return {
        "image_shape": (CRITIC_IMAGE_HEIGHT, CRITIC_IMAGE_WIDTH, CRITIC_IMAGE_CHANNELS),
        "resized_rgb": resized,
        "visual": visual,
        "meta": meta,
        "y1_emb": encode_candidate_1d_cnn(y1),
        "y2_emb": encode_candidate_1d_cnn(y2),
    }


__all__ = [
    "CRITIC_IMAGE_CHANNELS",
    "CRITIC_IMAGE_HEIGHT",
    "CRITIC_IMAGE_WIDTH",
    "CRITIC_META_FEATURE_NAMES",
    "DEFECT_HEAD_NAMES",
    "critic_v2_features",
    "encode_candidate_1d_cnn",
    "extract_meta_features",
    "preprocess_rgb_crop",
]
