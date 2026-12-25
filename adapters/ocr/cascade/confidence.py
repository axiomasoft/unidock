"""Confidence scoring, Conflict Cards and Conformal Risk Control threshold calibration."""
from collections.abc import Sequence
from dataclasses import dataclass
import hashlib
import json
import math
import re

TRAILING_SEP = re.compile(r"[+−-]?[0-9][0-9 .,]*[.,]")
DECIMAL_DOT_AMBIG = re.compile(r"[+−-]?[0-9]{1,3}\.[0-9]{3}")


def _mixed_script(text: str) -> bool:
    low = text.lower()
    has_cyr = any("а" <= c <= "я" or c == "ё" for c in low)
    has_lat = any("a" <= c <= "z" for c in low)
    return has_cyr and has_lat


def _clamp01(value: float) -> float:
    if not math.isfinite(value):
        return 0.0
    return max(0.0, min(1.0, float(value)))


@dataclass(frozen=True)
class ConfidenceScore:
    score: float
    signals: tuple[str, ...]
    conflict: bool
    needs_review: bool

    def to_dict(self) -> dict:
        return dict(
            score=round(self.score, 4),
            signals=list(self.signals),
            conflict=self.conflict,
            needs_review=self.needs_review,
        )


@dataclass(frozen=True)
class ConflictCard:
    card_id: str
    address: dict | None
    kind: str
    candidates: tuple[str, ...]
    confidence: float
    signals: tuple[str, ...]
    recommended_action: str

    def to_dict(self) -> dict:
        return dict(
            card_id=self.card_id,
            address=self.address,
            kind=self.kind,
            candidates=list(self.candidates),
            confidence=round(self.confidence, 4),
            signals=list(self.signals),
            recommended_action=self.recommended_action,
        )


def _card_id(kind: str, address: dict | None, candidates: Sequence[str], signals: Sequence[str]) -> str:
    payload = json.dumps(
        dict(kind=kind, address=address, candidates=list(candidates), signals=list(signals)),
        sort_keys=True,
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def cell_confidence(
    cell: dict,
    word_confidences: Sequence[float] | None = None,
    *,
    critic_score: float | None = None,
    arithmetic_status: str | None = None,
    threshold: float = 0.85,
) -> ConfidenceScore:
    """Compute a bounded [0, 1] confidence score and risk signals for a single cell."""
    signals: list[str] = []
    readings = cell.get("readings") or {}
    if not readings:
        return ConfidenceScore(0.0, ("empty_cell",), False, True)

    if word_confidences:
        norm = [_clamp01(c / 100.0 if c > 1.0 else c) for c in word_confidences]
        base = 0.6 * min(norm) + 0.4 * (sum(norm) / len(norm))
    else:
        base = 0.72 if len(readings) >= 2 else 0.65

    texts = [str(r.get("text", "")).strip() for r in readings.values() if r.get("text") is not None]
    conflict = bool(cell.get("conflict")) or len({t for t in texts if t}) > 1

    if cell.get("cross_engine"):
        base = min(1.0, base + 0.08)
        signals.append("cross_engine_agreement")

    if conflict:
        base = min(base, 0.45)
        signals.append("ocr_disagreement")

    for text in texts:
        if TRAILING_SEP.fullmatch(text):
            base = min(base, 0.35)
            if "decimal_risk" not in signals:
                signals.append("decimal_risk")
        elif DECIMAL_DOT_AMBIG.fullmatch(text):
            base = min(base, 0.55)
            if "separator_ambiguous" not in signals:
                signals.append("separator_ambiguous")
        if _mixed_script(text):
            base = min(base, 0.6)
            if "mixed_script" not in signals:
                signals.append("mixed_script")

    if critic_score is not None:
        cs = _clamp01(critic_score)
        base = min(base, cs)
        if cs < threshold:
            signals.append("critic_low_confidence")

    if arithmetic_status == "mismatch":
        # Arithmetic mismatch zeros confidence unconditionally (docs/internals/mathematics.md).
        base = 0.0
        conflict = True
        signals.append("arithmetic_mismatch")
    elif arithmetic_status in ("exact", "rounded", "verified_exact") and not conflict:
        # No silent confidence inflation on arithmetic agreement (cancelling +d/-d risk).
        signals.append(
            arithmetic_status if arithmetic_status == "verified_exact" else f"arithmetic_{arithmetic_status}"
        )

    score = _clamp01(base)
    needs_review = conflict or score < threshold or "arithmetic_mismatch" in signals
    return ConfidenceScore(round(score, 4), tuple(signals), conflict, needs_review)


def arithmetic_by_cell(records: Sequence[dict], arithmetic_checks: dict[int, str] | None = None) -> dict[int, str]:
    status_map: dict[int, str] = {}
    if arithmetic_checks:
        status_map.update(arithmetic_checks)
    for rec in records:
        if rec.get("kind") != "table":
            continue
        for check in rec.get("products") or ():
            status = check.get("status")
            if status not in ("mismatch", "exact", "rounded"):
                continue
            for cell_idx in check.get("cells") or ():
                prev = status_map.get(cell_idx)
                if prev == "mismatch":
                    continue
                status_map[cell_idx] = status
    return status_map


_arithmetic_by_cell = arithmetic_by_cell


def region_confidence(
    records: Sequence[dict],
    *,
    arithmetic_checks: dict[int, str] | None = None,
    critic_scores: dict[int, float] | None = None,
    threshold: float = 0.85,
) -> dict:
    """Summarize page/region confidence and emit Conflict Cards for unresolved cells."""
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
            try:
                word_confs[idx] = float(rec["confidence"])
            except (KeyError, TypeError, ValueError):
                pass

    arith = _arithmetic_by_cell(records, arithmetic_checks)
    cell_scores: list[ConfidenceScore] = []
    cards: list[ConflictCard] = []
    cell_idx = 0
    for rec_pos, rec in enumerate(records, 1):
        if rec.get("kind") != "cell":
            continue
        confs = [
            word_confs[w_id]
            for reading in (rec.get("readings") or {}).values()
            for w_id in (reading.get("words") or ())
            if w_id in word_confs
        ]
        cs = cell_confidence(
            rec,
            confs or None,
            critic_score=(critic_scores or {}).get(cell_idx),
            arithmetic_status=arith.get(cell_idx),
            threshold=threshold,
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
            kind = "arithmetic_mismatch" if "arithmetic_mismatch" in cs.signals else (
                "ocr_disagreement" if cs.conflict else "low_confidence"
            )
            addr = dict(
                row=rec_pos,
                rows=rec.get("rows"),
                columns=rec.get("columns"),
                pdf_mpt=rec.get("pdf_mpt"),
            )
            action = "escalate_visual" if (cs.conflict or cs.score < threshold) else "verify_local"
            cards.append(
                ConflictCard(
                    card_id=_card_id(kind, addr, candidates, cs.signals),
                    address=addr,
                    kind=kind,
                    candidates=candidates,
                    confidence=cs.score,
                    signals=cs.signals,
                    recommended_action=action,
                )
            )
        cell_idx += 1

    if cell_scores:
        min_conf = min(s.score for s in cell_scores)
        mean_conf = sum(s.score for s in cell_scores) / len(cell_scores)
        conflicts = sum(1 for s in cell_scores if s.conflict)
        low = sum(1 for s in cell_scores if s.needs_review)
        page_conf = mean_conf if not layer_conflicts else min(mean_conf, 0.5)
    elif word_confs:
        norm = [_clamp01(c / 100.0 if c > 1.0 else c) for c in word_confs.values()]
        min_conf = min(norm)
        mean_conf = sum(norm) / len(norm)
        conflicts = 0
        low = sum(1 for c in norm if c < threshold)
        page_conf = mean_conf if not layer_conflicts else min(mean_conf, 0.5)
    else:
        min_conf = None
        mean_conf = None
        conflicts = 0
        low = 0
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


@dataclass(frozen=True)
class ConformalCalibrator:
    """Conformal Risk Control threshold selector with finite-sample fail-closed bound."""

    threshold: float
    alpha: float
    sample_count: int
    bound: float = 1.0
    empirical_risk: float = 0.0

    @classmethod
    def fit(
        cls,
        samples: Sequence[tuple[float, float]],
        *,
        alpha: float = 0.02,
        bound: float = 1.0,
    ) -> "ConformalCalibrator":
        """Find the smallest threshold lambda in [0, 1] keeping finite-sample risk <= alpha.

        Each sample is `(confidence_score, loss)` with `0 <= loss <= bound`.
        Risk at threshold `lam`: `(sum(loss for c, loss in samples if c >= lam) + bound) / (n + 1)`.
        When `n` is too small (`bound / (n + 1) > alpha`), fail closed with `threshold = 1.0`.
        """
        if not 0.0 < alpha < 1.0:
            raise ValueError("alpha must be in (0, 1)")
        if bound <= 0.0:
            raise ValueError("bound must be positive")
        n = len(samples)
        if n == 0 or bound / (n + 1) > alpha:
            return cls(threshold=1.0, alpha=alpha, sample_count=n, bound=bound, empirical_risk=bound)

        cleaned = [(_clamp01(c), max(0.0, min(bound, float(loss)))) for c, loss in samples]
        candidates = sorted({c for c, _ in cleaned} | {1.0})
        for lam in candidates:
            accepted_losses = [loss for c, loss in cleaned if c >= lam]
            risk = (sum(accepted_losses) + bound) / (n + 1)
            if risk <= alpha:
                emp = (sum(accepted_losses) / len(accepted_losses)) if accepted_losses else 0.0
                return cls(
                    threshold=round(lam, 4),
                    alpha=alpha,
                    sample_count=n,
                    bound=bound,
                    empirical_risk=round(emp, 4),
                )
        return cls(threshold=1.0, alpha=alpha, sample_count=n, bound=bound, empirical_risk=0.0)

    def should_accept(self, confidence: float) -> bool:
        return self.threshold < 1.0 and _clamp01(confidence) >= self.threshold

    def to_dict(self) -> dict:
        return dict(
            threshold=self.threshold,
            alpha=self.alpha,
            sample_count=self.sample_count,
            bound=self.bound,
            empirical_risk=self.empirical_risk,
        )

    @classmethod
    def from_dict(cls, data: dict) -> "ConformalCalibrator":
        return cls(
            threshold=float(data["threshold"]),
            alpha=float(data["alpha"]),
            sample_count=int(data["sample_count"]),
            bound=float(data.get("bound", 1.0)),
            empirical_risk=float(data.get("empirical_risk", 0.0)),
        )
