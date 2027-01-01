"""CPU-only local AI model bundle resolution and page cell scoring for OCR service."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any

from adapters.ocr.arbitration.reading_arbiter import winning_word_confs
from adapters.ocr.cascade.confidence import arithmetic_by_cell, cell_confidence, region_confidence
from adapters.ocr.engines.model_loader import (
    ModelBundleLoader,
    ModelLoadPolicy,
    ReloadableModelBundle,
    VerifiedModelBundle,
)
from adapters.ocr.engines.registry import EngineRegistry, EngineRequest

DEFAULT_CALIBRATION_THRESHOLD = 0.85


def model_fingerprint(bundle: VerifiedModelBundle | None) -> str:
    """Bind the selected registry versions and exact artifact bytes, independent of mount and epoch."""
    if bundle is None:
        return ""
    if not bundle.loaded_versions or not bundle.artifact_shas:
        raise ValueError("empty_ocr_model_profile")
    # Staging a successor moves the promoted version from -tuned to -stable.
    # Its manifest and the artifacts actually used for inference remain the same.
    versions = sorted(
        {(entry["engine"], entry["task"], entry["version"].lower()) for entry in bundle.loaded_versions.values()}
    )
    data = {"versions": versions, "artifacts": bundle.artifact_shas}
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def pinned_models(
    source: VerifiedModelBundle | ReloadableModelBundle | None,
    expected: str,
) -> VerifiedModelBundle | None:
    bundle = source.get() if isinstance(source, ReloadableModelBundle) else source
    if model_fingerprint(bundle) != expected:
        raise ValueError("ocr_model_profile_changed")
    return bundle


def ocr_method(base: str, fingerprint: str) -> str:
    if not fingerprint:
        return base
    if len(fingerprint) != 64 or any(c not in "0123456789abcdef" for c in fingerprint):
        raise ValueError("invalid_ocr_model_profile")
    return hashlib.sha256(f"ocr-page-v1:{base}:{fingerprint}".encode()).hexdigest()


def resolve_model_bundle(
    model_bundle: VerifiedModelBundle | ReloadableModelBundle | None = None,
    registry_root: Path | str | None = None,
    model_load_policy: ModelLoadPolicy | None = None,
) -> VerifiedModelBundle | None:
    """Resolve a verified model bundle once per page (supports ReloadableModelBundle hot-reload)."""
    if isinstance(model_bundle, ReloadableModelBundle):
        return model_bundle.get()
    if model_bundle is not None:
        return model_bundle
    if registry_root is not None:
        return ModelBundleLoader(registry_root, policy=model_load_policy).load_bundle()
    return None


def resolve_calibration_threshold(model_bundle: VerifiedModelBundle | None) -> float:
    """Extract a validated decision threshold in `(0, 1)` from `cascade_calibration`, else default."""
    cal = getattr(model_bundle, "cascade_calibration", None)
    if not isinstance(cal, Mapping):
        return DEFAULT_CALIBRATION_THRESHOLD
    for key in ("threshold", "recommended_threshold"):
        raw = cal.get(key)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            val = float(raw)
            if math.isfinite(val) and 0.0 < val < 1.0:
                return val
    return DEFAULT_CALIBRATION_THRESHOLD


def _cell_meta_from_words(cell: Mapping[str, Any], word_confs: Mapping[int, float]) -> dict[str, Any]:
    confs = winning_word_confs(cell, word_confs)
    mean_conf = (sum(confs) / len(confs)) if confs else 0.0
    readings = cell.get("readings") or {}
    texts = [str(v.get("text") or "").strip() for v in readings.values() if isinstance(v, Mapping)]
    y1 = texts[0] if texts else ""
    y2 = texts[1] if len(texts) > 1 else y1
    return {
        "y1": y1,
        "y2": y2,
        "ctc_stats": {"mean_confidence": max(0.0, min(1.0, float(mean_conf)))},
    }


def _score_cells_with_critic_cpu(
    rows: list[dict[str, Any]],
    rectified_img: Any,
    word_confs: Mapping[int, float],
    *,
    critic_model: Any,
    critic_engine: Any,
) -> dict[int, float]:
    """Run CPU-only `MultiTaskCellCriticV2` scoring across table cell crops."""
    if rectified_img is None or (critic_model is None and critic_engine is None):
        return {}
    w, h = rectified_img.size
    scores: dict[int, float] = {}
    cell_idx = 0
    for rec in rows:
        if rec.get("kind") != "cell":
            continue
        cur_idx = cell_idx
        cell_idx += 1
        raw_box = rec.get("box")
        if not isinstance(raw_box, (list, tuple)) or len(raw_box) != 4:
            continue
        try:
            x0, y0, x1, y1 = (
                max(0, min(w, int(raw_box[0]))),
                max(0, min(h, int(raw_box[1]))),
                max(0, min(w, int(raw_box[2]))),
                max(0, min(h, int(raw_box[3]))),
            )
        except (TypeError, ValueError):
            continue
        if x1 <= x0 or y1 <= y0:
            continue
        crop = rectified_img.crop((x0, y0, x1, y1))
        meta = _cell_meta_from_words(rec, word_confs)
        if critic_model is not None:
            pred = critic_model.predict(crop, y1=meta["y1"], y2=meta["y2"], ctc_stats=meta["ctc_stats"])
            if math.isfinite(pred.confidence):
                scores[cur_idx] = float(pred.confidence)
        elif critic_engine is not None:
            req = EngineRequest(
                source_sha="",
                page=1,
                crop_box=(x0, y0, x1, y1),
                dpi=300,
                matrix=None,
                image=crop,
                metadata=meta,
            )
            res = critic_engine.run(req)
            if res.status == "OK" and math.isfinite(res.confidence):
                scores[cur_idx] = float(res.confidence)
    return scores


def score_page_with_local_models(
    rows: list[dict[str, Any]],
    region: dict[str, Any],
    *,
    rectified_img: Any = None,
    model_bundle: VerifiedModelBundle | None = None,
    registry: EngineRegistry | None = None,
) -> None:
    """Score page cells using CPU-only local `critic_v2` and calibrated threshold when available."""
    word_confs: dict[int, float] = {}
    for idx, rec in enumerate(rows, 1):
        if rec.get("kind") == "word":
            with suppress(KeyError, TypeError, ValueError):
                word_confs[idx] = float(rec["confidence"])
    arith = arithmetic_by_cell(rows)
    critic_model = getattr(model_bundle, "critic_v2", None)
    critic_engine = None
    if critic_model is None and registry is not None:
        cand = registry.get("multitask_critic_v2")
        if cand is not None and cand.spec.enabled:
            critic_engine = cand
    critic_scores = _score_cells_with_critic_cpu(
        rows,
        rectified_img,
        word_confs,
        critic_model=critic_model,
        critic_engine=critic_engine,
    )
    cell_idx = 0
    for rec in rows:
        if rec.get("kind") != "cell":
            continue
        confs = winning_word_confs(rec, word_confs)
        c_score = critic_scores.get(cell_idx)
        rec["confidence"] = cell_confidence(
            rec,
            confs or None,
            arithmetic_status=arith.get(cell_idx),
            critic_score=c_score,
        ).score
        cell_idx += 1
    threshold = resolve_calibration_threshold(model_bundle)
    summary = region_confidence(
        rows,
        critic_scores=critic_scores or None,
        threshold=threshold,
    )
    region["uncertainty_summary"] = summary
    region["confidence"] = summary["page_confidence"]
    if model_bundle is not None:
        region["model_bundle"] = {
            "catalog_epoch": int(model_bundle.catalog_epoch),
            "artifacts": dict(model_bundle.artifact_shas),
        }


__all__ = [
    "DEFAULT_CALIBRATION_THRESHOLD",
    "resolve_calibration_threshold",
    "resolve_model_bundle",
    "score_page_with_local_models",
]
