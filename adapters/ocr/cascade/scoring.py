"""3-layer confidence estimator: hard veto, feature extraction, cold-start survival, routing zones."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from adapters.ocr.cascade.post_calibration import (
    BetaCalibrator,
    InductiveVennAbers,
    TreeEnsembleMetaScorer,
)
from adapters.ocr.cascade.post_calibration import (
    clamp01 as _clamp01,
)
from adapters.ocr.cascade.scoring_features import (
    _BALANCE_STATUS_CODE as _BALANCE_STATUS_CODE,
)
from adapters.ocr.cascade.scoring_features import (
    _NAN as _NAN,
)
from adapters.ocr.cascade.scoring_features import (
    DECIMAL_DOT_AMBIG as DECIMAL_DOT_AMBIG,
)
from adapters.ocr.cascade.scoring_features import (
    META_FEATURE_NAMES,
    _cold_start_probability,
    apply_hard_veto,
    extract_cell_features,
    infer_cell_stratum,
)
from adapters.ocr.cascade.scoring_features import (
    TRAILING_SEP as TRAILING_SEP,
)
from adapters.ocr.cascade.scoring_features import (
    _kish_agreement as _kish_agreement,
)
from adapters.ocr.cascade.scoring_features import (
    _logit as _logit,
)
from adapters.ocr.cascade.scoring_features import (
    _mixed_script as _mixed_script,
)
from adapters.ocr.cascade.scoring_features import (
    _normalized_edit_distance as _normalized_edit_distance,
)


@dataclass(frozen=True)
class ConfidenceScore:
    score: float
    signals: tuple[str, ...]
    conflict: bool
    needs_review: bool
    veto_escalate: bool = False
    stratum: tuple[str, str] = ("pdf_scan", "non_critical_text")
    zone: str = "escalate"

    def to_dict(self) -> dict[str, Any]:
        return {
            "score": round(self.score, 4),
            "signals": list(self.signals),
            "conflict": self.conflict,
            "needs_review": self.needs_review,
            "veto_escalate": self.veto_escalate,
            "stratum": list(self.stratum),
            "zone": self.zone,
        }


@dataclass(frozen=True)
class ConflictCard:
    card_id: str
    address: dict | None
    kind: str
    candidates: tuple[str, ...]
    confidence: float
    signals: tuple[str, ...]
    recommended_action: str
    stratum: tuple[str, str] = ("pdf_scan", "non_critical_text")
    zone: str = "escalate"

    def to_dict(self) -> dict[str, Any]:
        return {
            "card_id": self.card_id,
            "address": self.address,
            "kind": self.kind,
            "candidates": list(self.candidates),
            "confidence": round(self.confidence, 4),
            "signals": list(self.signals),
            "recommended_action": self.recommended_action,
            "stratum": list(self.stratum),
            "zone": self.zone,
        }


def _card_id(kind: str, address: dict | None, candidates: Sequence[str], signals: Sequence[str]) -> str:
    payload = json.dumps(
        {"kind": kind, "address": address, "candidates": list(candidates), "signals": list(signals)},
        sort_keys=True,
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def classify_zone(
    score: float,
    *,
    threshold_lambda: float,
    threshold_review: float | None = None,
    veto_escalate: bool = False,
    conflict: bool = False,
) -> str:
    """Strict 3-zone routing decision (`c > lambda`, never `>=`)."""
    if veto_escalate or conflict:
        return "escalate"
    s = _clamp01(score)
    if threshold_lambda < 1.0 and s > threshold_lambda:
        return "auto_accept"
    rev = threshold_lambda if threshold_review is None else threshold_review
    if rev < 1.0 and s > rev:
        return "review_local"
    return "escalate"


def cell_confidence(
    cell: Mapping[str, Any],
    word_confidences: Sequence[float] | None = None,
    *,
    critic_score: float | None = None,
    arithmetic_status: str | None = None,
    balance_degree: float | None = None,
    visual_features: Mapping[str, float] | None = None,
    drift_features: Mapping[str, float] | None = None,
    meta_scorer: TreeEnsembleMetaScorer | None = None,
    calibrator: BetaCalibrator | InductiveVennAbers | None = None,
    threshold: float = 0.85,
    review_threshold: float | None = None,
    modality: str = "pdf_scan",
) -> ConfidenceScore:
    """Run the 3-layer confidence estimator with strict `score > threshold` routing."""
    stratum = infer_cell_stratum(cell, modality=modality)
    state = str(cell.get("value_state") or cell.get("state") or "").lower()
    if state == "empty" and not (cell.get("readings") or {}):
        return ConfidenceScore(1.0, ("ink_verified_empty",), False, False, False, stratum, "auto_accept")
    veto, veto_sigs = apply_hard_veto(cell, arithmetic_status=arithmetic_status)
    if veto:
        return ConfidenceScore(0.0, veto_sigs, "arithmetic_mismatch" in veto_sigs, True, True, stratum, "escalate")
    features = extract_cell_features(
        cell,
        word_confidences,
        critic_score=critic_score,
        arithmetic_status=arithmetic_status,
        balance_degree=balance_degree,
        visual_features=visual_features,
        drift_features=drift_features,
    )
    signals: list[str] = []
    conflict = features["ocr_disagreement_flag"] > 0.5
    if features["cross_engine_flag"] > 0.5:
        signals.append("cross_engine_agreement")
    if conflict:
        signals.append("ocr_disagreement")
    if features["has_trailing_sep"] > 0.5:
        signals.append("decimal_risk")
    elif features["has_ambiguous_dot"] > 0.5:
        signals.append("separator_ambiguous")
    if features["has_mixed_script"] > 0.5:
        signals.append("mixed_script")
    if critic_score is not None and _clamp01(critic_score) <= threshold:
        signals.append("critic_low_confidence")
    if arithmetic_status in ("exact", "rounded", "verified_exact") and not conflict:
        signals.append(
            arithmetic_status if arithmetic_status == "verified_exact" else f"arithmetic_{arithmetic_status}"
        )
    raw_prob = (
        meta_scorer.predict_proba(features)
        if meta_scorer is not None
        else _cold_start_probability(features, critic_score=critic_score)
    )
    score = round(_clamp01(calibrator.predict(raw_prob) if calibrator is not None else raw_prob), 4)
    zone = classify_zone(
        score, threshold_lambda=threshold, threshold_review=review_threshold, veto_escalate=False, conflict=conflict
    )
    return ConfidenceScore(score, tuple(signals), conflict, zone != "auto_accept", False, stratum, zone)


def arithmetic_by_cell(records: Sequence[dict], arithmetic_checks: dict[int, str] | None = None) -> dict[int, str]:
    status_map: dict[int, str] = dict(arithmetic_checks) if arithmetic_checks else {}
    for rec in records:
        if rec.get("kind") != "table":
            continue
        for check in rec.get("products") or ():
            status = check.get("status")
            if status not in ("mismatch", "exact", "rounded"):
                continue
            for cell_idx in check.get("cells") or ():
                if status_map.get(cell_idx) != "mismatch":
                    status_map[cell_idx] = status
    return status_map


_arithmetic_by_cell = arithmetic_by_cell


def region_confidence(
    records: Sequence[dict],
    *,
    arithmetic_checks: dict[int, str] | None = None,
    critic_scores: dict[int, float] | None = None,
    meta_scorer: TreeEnsembleMetaScorer | None = None,
    calibrator: BetaCalibrator | InductiveVennAbers | None = None,
    drift_features_by_cell: dict[int, Mapping[str, float]] | None = None,
    threshold: float = 0.85,
    review_threshold: float | None = None,
    stratum_thresholds: Mapping[tuple[str, str], tuple[float, float]] | None = None,
    modality: str = "pdf_scan",
) -> dict[str, Any]:
    """Summarize page/region confidence across strata and emit Conflict Cards."""
    if not records:
        return dict(
            status="OCR_EMPTY",
            page_confidence=0.0,
            min_cell_confidence=None,
            mean_cell_confidence=None,
            conflict_count=0,
            low_confidence_count=0,
            gap_count=0,
            layer_conflicts=[],
            conflict_cards=[],
        )
    region = records[0] if records[0].get("kind") == "region" else {}
    gaps = list(region.get("gaps") or [])
    status = region.get("status") or ("OK" if len(records) > 1 else "OCR_EMPTY")
    layer_conflicts = [g for g in gaps if "layers_unresolved" in g or g == "hidden_layer" or "image_sets" in g]
    word_confs: dict[int, float] = {}
    for idx, rec in enumerate(records, 1):
        if rec.get("kind") == "word":
            with suppress(KeyError, TypeError, ValueError):
                word_confs[idx] = float(rec["confidence"])
    arith = _arithmetic_by_cell(records, arithmetic_checks)
    cell_scores: list[ConfidenceScore] = []
    cards: list[ConflictCard] = []
    cell_idx = 0
    for rec_pos, rec in enumerate(records, 1):
        if rec.get("kind") != "cell":
            continue
        from adapters.ocr.arbitration.reading_arbiter import winning_word_confs

        confs = winning_word_confs(rec, word_confs)
        st = infer_cell_stratum(rec, modality=modality)
        lam_auto, lam_rev = (
            stratum_thresholds.get(st, (1.0, 1.0))
            if stratum_thresholds is not None
            else (threshold, threshold if review_threshold is None else review_threshold)
        )
        cs = cell_confidence(
            rec,
            confs or None,
            critic_score=(critic_scores or {}).get(cell_idx),
            arithmetic_status=arith.get(cell_idx),
            meta_scorer=meta_scorer,
            calibrator=calibrator,
            drift_features=(drift_features_by_cell or {}).get(cell_idx),
            threshold=lam_auto,
            review_threshold=lam_rev,
            modality=modality,
        )
        cell_scores.append(cs)
        if cs.needs_review:
            candidates = tuple(
                dict.fromkeys(
                    str(r.get("text", "")).strip()
                    for r in (rec.get("readings") or {}).values()
                    if str(r.get("text", "")).strip()
                )
            )
            kind = (
                "arithmetic_mismatch"
                if "arithmetic_mismatch" in cs.signals
                else ("ocr_disagreement" if cs.conflict else "low_confidence")
            )
            addr = {
                "row": rec_pos,
                "rows": rec.get("rows"),
                "columns": rec.get("columns"),
                "pdf_mpt": rec.get("pdf_mpt"),
            }
            cards.append(
                ConflictCard(
                    _card_id(kind, addr, candidates, cs.signals),
                    addr,
                    kind,
                    candidates,
                    cs.score,
                    cs.signals,
                    "escalate_visual" if cs.zone == "escalate" else "verify_local",
                    cs.stratum,
                    cs.zone,
                )
            )
        cell_idx += 1
    min_conf: float | None
    mean_conf: float | None
    if cell_scores:
        min_conf, mean_conf = min(s.score for s in cell_scores), sum(s.score for s in cell_scores) / len(cell_scores)
        conflicts, low = sum(1 for s in cell_scores if s.conflict), sum(1 for s in cell_scores if s.needs_review)
        page_conf = mean_conf if not layer_conflicts else min(mean_conf, 0.5)
    elif word_confs:
        norm = [_clamp01(c / 100.0 if c > 1.0 else c) for c in word_confs.values()]
        min_conf, mean_conf, conflicts = min(norm), sum(norm) / len(norm), 0
        low = sum(1 for c in norm if not (threshold < 1.0 and c > threshold))
        page_conf = mean_conf if not layer_conflicts else min(mean_conf, 0.5)
    else:
        min_conf = mean_conf = None
        conflicts = low = 0
        page_conf = 1.0 if status == "NATIVE_ONLY" else 0.0
    if status in ("EMPTY_RENDER", "RENDER_FAILED", "OCR_EMPTY"):
        page_conf = 0.0
    return dict(
        status=status,
        page_confidence=round(_clamp01(page_conf), 4),
        min_cell_confidence=round(min_conf, 4) if min_conf is not None else None,
        mean_cell_confidence=round(mean_conf, 4) if mean_conf is not None else None,
        conflict_count=conflicts,
        low_confidence_count=low,
        gap_count=len(gaps),
        layer_conflicts=layer_conflicts,
        conflict_cards=[c.to_dict() for c in cards],
    )


def load_scoring_artifacts(
    bundle: Any,
) -> tuple[TreeEnsembleMetaScorer | None, BetaCalibrator | InductiveVennAbers | None]:
    """Materialize verified meta-scorer and post-calibrator instances from a VerifiedModelBundle."""
    meta_raw = getattr(bundle, "meta_scorer", None)
    cal_raw = getattr(bundle, "post_calibrator", None)
    meta_scorer = TreeEnsembleMetaScorer.from_dict(meta_raw) if isinstance(meta_raw, Mapping) else None
    calibrator: BetaCalibrator | InductiveVennAbers | None = None
    if isinstance(cal_raw, Mapping):
        kind = str(cal_raw.get("kind") or "").lower()
        if kind == "beta":
            calibrator = BetaCalibrator.from_dict(cal_raw)
        elif kind == "ivap":
            calibrator = InductiveVennAbers.from_dict(cal_raw)
        else:
            raise ValueError(f"unsupported_post_calibrator_kind:{kind}")
    return meta_scorer, calibrator


__all__ = [
    "BetaCalibrator",
    "ConfidenceScore",
    "ConflictCard",
    "InductiveVennAbers",
    "META_FEATURE_NAMES",
    "TreeEnsembleMetaScorer",
    "_arithmetic_by_cell",
    "apply_hard_veto",
    "arithmetic_by_cell",
    "cell_confidence",
    "classify_zone",
    "extract_cell_features",
    "infer_cell_stratum",
    "load_scoring_artifacts",
    "region_confidence",
]
