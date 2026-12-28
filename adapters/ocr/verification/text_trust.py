"""Plugin-based twelve hard trust gates (G0-G11) and weighted score for native PDF text layers."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from adapters.ocr.verification.text_trust_lexicon import (
    _EN_VOWELS,
    _LAT1_MOJIBAKE,
    _RU_COMMON_BIGRAMS,
    _RU_LETTERS,
    _RU_VOWELS,
    _TECH_SPLIT_RE,
)

TRUST_SCORE_MIN = 0.88
MAX_R_UNMAP = 0.005
MAX_R_BAD = 0.005
MAX_R_TYPE3 = 0.02
MAX_R_OCC = 0.001
MAX_R_GHOST = 0.02
MAX_R_ACTUAL = 0.005
MAX_R_INK = 0.12
MAX_R_MIXED = 0.03
MAX_R_LAT1 = 0.05
MIN_R_VOWEL = 0.16
MAX_R_VOWEL = 0.72
MIN_R_BG_RU = 0.75
MAX_R_WIDTH = 0.10
MAX_R_GLUED = 0.05


@dataclass(frozen=True)
class TrustPolicy:
    """Typed thresholds for G0-G11 hard gates and minimum trust score."""

    trust_score_min: float = TRUST_SCORE_MIN
    max_r_unmap: float = MAX_R_UNMAP
    max_r_bad: float = MAX_R_BAD
    max_r_type3: float = MAX_R_TYPE3
    max_r_occ: float = MAX_R_OCC
    max_r_ghost: float = MAX_R_GHOST
    max_r_actual: float = MAX_R_ACTUAL
    max_r_ink: float = MAX_R_INK
    max_r_mixed: float = MAX_R_MIXED
    max_r_lat1: float = MAX_R_LAT1
    min_r_vowel: float = MIN_R_VOWEL
    max_r_vowel: float = MAX_R_VOWEL
    min_r_bg_ru: float = MIN_R_BG_RU
    max_r_width: float = MAX_R_WIDTH
    max_r_glued: float = MAX_R_GLUED


@dataclass(frozen=True)
class TrustSignal:
    """Named trust gate rule returning True when a hard gate fails."""

    gate_id: str
    failed_fn: Callable[[Mapping[str, float | None], int, TrustPolicy], bool]


@dataclass(frozen=True)
class TrustAssessment:
    trustworthy: bool
    suspicious_text_layer: bool
    score: float
    failed_gates: tuple[str, ...] = ()
    metrics: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "trustworthy": self.trustworthy,
            "suspicious_text_layer": self.suspicious_text_layer,
            "score": round(self.score, 4),
            "failed_gates": list(self.failed_gates),
            "metrics": {k: round(v, 4) for k, v in self.metrics.items()},
        }


def _is_cyr(ch: str) -> bool:
    return ch.lower() in _RU_LETTERS


def _is_lat(ch: str) -> bool:
    c = ch.lower()
    return "a" <= c <= "z"


def _compute_r_bad(text: str) -> float:
    if not text:
        return 0.0
    bad = sum(
        1 for ch in text if ch == "\ufffd" or "\ue000" <= ch <= "\uf8ff" or (ord(ch) < 0x20 and ch not in "\n\r\t")
    )
    return bad / len(text)


def _compute_r_mixed(text: str) -> float:
    tokens = [t for t in _TECH_SPLIT_RE.split(text) if len(t) >= 3]
    alpha_tokens = [t for t in tokens if any(_is_cyr(c) or _is_lat(c) for c in t)]
    if not alpha_tokens:
        return 0.0
    mixed_count = 0
    for tok in alpha_tokens:
        letters = [c for c in tok if _is_cyr(c) or _is_lat(c)]
        digits = [c for c in tok if c.isdigit()]
        if digits and len(letters) <= 2:
            continue
        if any(_is_cyr(c) for c in letters) and any(_is_lat(c) for c in letters):
            mixed_count += 1
    return mixed_count / len(alpha_tokens)


def _compute_r_lat1(text: str) -> float:
    non_ws = [c for c in text if not c.isspace()]
    if not non_ws:
        return 0.0
    return sum(1 for c in non_ws if c in _LAT1_MOJIBAKE) / len(non_ws)


def _detect_caesar_shift(text: str, explicit_shift: int | None) -> int:
    if explicit_shift is not None:
        return int(explicit_shift)
    words = [w for w in text.split() if len(w) >= 4]
    if len(words) < 5:
        return 0
    shifted = sum(1 for w in words if sum(1 for c in w if 0x21 <= ord(c) <= 0x40 and not c.isdigit()) >= len(w) * 0.6)
    return 29 if (shifted / len(words)) >= 0.45 else 0


def _compute_r_vowel(text: str) -> float | None:
    letters = [c.lower() for c in text if _is_cyr(c) or _is_lat(c)]
    if len(letters) < 20:
        return None
    return sum(1 for c in letters if c in _RU_VOWELS or c in _EN_VOWELS) / len(letters)


def _compute_r_bg_ru(text: str) -> float | None:
    low = text.lower()
    bigrams = [low[i : i + 2] for i in range(len(low) - 1) if low[i] in _RU_LETTERS and low[i + 1] in _RU_LETTERS]
    if len(bigrams) < 25:
        return None
    return sum(1 for bg in bigrams if bg in _RU_COMMON_BIGRAMS) / len(bigrams)


def _compute_r_glued(text: str) -> float:
    tokens = [t for t in _TECH_SPLIT_RE.split(text) if t]
    if not tokens:
        return 0.0
    return sum(1 for t in tokens if len(t) >= 28 and sum(c.isalpha() for c in t) >= 24) / len(tokens)


def _compute_r_ink(meta: dict[str, Any], thumb: Any | None) -> float:
    native = meta.get("native") or {}
    if native.get("r_ink") is not None:
        return float(native["r_ink"])
    ink = meta.get("ink_check")
    if isinstance(ink, dict) and "mismatch_ratio" in ink:
        return float(ink["mismatch_ratio"])
    visible = (native.get("visible") or "").strip()
    if not visible or thumb is None:
        return 0.0
    gray = thumb.convert("L")
    if sum(gray.histogram()[:245]) == 0:
        return 0.0
    glyphs = native.get("glyphs") or []
    if not glyphs:
        return 0.0
    checked = empty = 0
    tw, th = gray.size
    for g in glyphs[:128]:
        box = g.get("px") if isinstance(g, dict) else None
        ch = (g.get("text") if isinstance(g, dict) else "") or ""
        if not box or len(box) != 4 or not ch.strip():
            continue
        x0, y0, x1, y1 = (int(v) for v in box)
        x0, y0 = max(0, x0), max(0, y0)
        x1, y1 = min(tw, max(x0 + 1, x1)), min(th, max(y0 + 1, y1))
        checked += 1
        if sum(gray.crop((x0, y0, x1, y1)).histogram()[:245]) == 0:
            empty += 1
    return (empty / checked) if checked > 0 else 0.0


def _extract_trust_metrics(meta: dict[str, Any], thumb: Any | None) -> tuple[dict[str, float | None], int]:
    native = meta.get("native") or {}
    visible = native.get("visible") or ""
    metrics: dict[str, float | None] = {
        "r_unmap": float(native.get("r_unmap", 0.0)),
        "r_bad": max(float(native.get("r_bad", 0.0)), _compute_r_bad(visible)),
        "r_type3": float(native.get("r_type3", 0.0)),
        "r_occ": float(native.get("r_occ", 0.0)),
        "r_ghost": float(native.get("r_ghost", 0.0)),
        "r_actual": float(native.get("r_actual", 0.0)),
        "r_ink": _compute_r_ink(meta, thumb),
        "r_mixed": float(native["r_mixed"]) if "r_mixed" in native else _compute_r_mixed(visible),
        "r_lat1": float(native["r_lat1"]) if "r_lat1" in native else _compute_r_lat1(visible),
        "d_shift": float(_detect_caesar_shift(visible, native.get("d_shift"))),
        "r_vowel": float(native["r_vowel"]) if "r_vowel" in native else _compute_r_vowel(visible),
        "r_bg_ru": float(native["r_bg_ru"]) if "r_bg_ru" in native else _compute_r_bg_ru(visible),
        "r_width": float(native.get("r_width", 0.0)),
        "r_glued": float(native["r_glued"]) if "r_glued" in native else _compute_r_glued(visible),
    }
    return metrics, int(native.get("numeric_unmap", 0))


DEFAULT_TRUST_SIGNALS: tuple[TrustSignal, ...] = (
    TrustSignal("G0", lambda m, nu, p: (m["r_unmap"] or 0.0) > p.max_r_unmap or nu > 0),
    TrustSignal("G1", lambda m, _nu, p: (m["r_bad"] or 0.0) > p.max_r_bad),
    TrustSignal("G2", lambda m, _nu, p: (m["r_type3"] or 0.0) > p.max_r_type3),
    TrustSignal(
        "G3",
        lambda m, _nu, p: (m["r_occ"] or 0.0) > p.max_r_occ
        or (m["r_ghost"] or 0.0) > p.max_r_ghost
        or (m["r_actual"] or 0.0) > p.max_r_actual,
    ),
    TrustSignal("G4", lambda m, _nu, p: (m["r_ink"] or 0.0) > p.max_r_ink),
    TrustSignal("G5", lambda m, _nu, p: (m["r_mixed"] or 0.0) > p.max_r_mixed),
    TrustSignal("G6", lambda m, _nu, p: (m["r_lat1"] or 0.0) > p.max_r_lat1),
    TrustSignal("G7", lambda m, _nu, _p: (m["d_shift"] or 0.0) != 0.0),
    TrustSignal(
        "G8", lambda m, _nu, p: m["r_vowel"] is not None and not (p.min_r_vowel <= m["r_vowel"] <= p.max_r_vowel)
    ),
    TrustSignal("G9", lambda m, _nu, p: m["r_bg_ru"] is not None and m["r_bg_ru"] < p.min_r_bg_ru),
    TrustSignal("G10", lambda m, _nu, p: (m["r_width"] or 0.0) > p.max_r_width),
    TrustSignal("G11", lambda m, _nu, p: (m["r_glued"] or 0.0) > p.max_r_glued),
)


def _weighted_trust_score(m: Mapping[str, float | None]) -> float:
    bg_term = m["r_bg_ru"] if m["r_bg_ru"] is not None else 0.92
    vowel_term = 1.0 if m["r_vowel"] is None else max(0.0, 1.0 - abs(m["r_vowel"] - 0.42) * 1.4)
    score = (
        0.22 * (1.0 - min(1.0, (m["r_unmap"] or 0.0) * 20.0))
        + 0.18 * (1.0 - min(1.0, (m["r_bad"] or 0.0) * 20.0))
        + 0.12 * (1.0 - min(1.0, (m["r_type3"] or 0.0) * 5.0))
        + 0.12 * (1.0 - min(1.0, (m["r_ink"] or 0.0) * 3.0))
        + 0.08 * (1.0 - min(1.0, (m["r_mixed"] or 0.0) * 10.0))
        + 0.08 * (1.0 - min(1.0, (m["r_lat1"] or 0.0) * 8.0))
        + 0.08 * min(1.0, bg_term / 0.85)
        + 0.06 * vowel_term
        + 0.06 * (1.0 - min(1.0, (m["r_glued"] or 0.0) * 6.0))
    )
    return max(0.0, min(1.0, score)) if math.isfinite(score) else 0.0


_DEFAULT_TRUST_POLICY = TrustPolicy()


def text_layer_trustworthy(
    meta: dict[str, Any],
    thumb: Any | None = None,
    *,
    is_vector_drawing: bool = False,
    policy: TrustPolicy = _DEFAULT_TRUST_POLICY,
    signals: Sequence[TrustSignal] = DEFAULT_TRUST_SIGNALS,
) -> TrustAssessment:
    """Evaluate hard gates G0-G11 and weighted score S >= 0.88 on a PDF page text layer."""
    native = meta.get("native") or {}
    if not (native.get("visible") or "").strip():
        return TrustAssessment(trustworthy=False, suspicious_text_layer=False, score=0.0)
    raw_metrics, numeric_unmap = _extract_trust_metrics(meta, thumb)
    failed = tuple(sig.gate_id for sig in signals if sig.failed_fn(raw_metrics, numeric_unmap, policy))
    score = _weighted_trust_score(raw_metrics)
    suspicious = bool(failed) or score < policy.trust_score_min
    blocked_by_layer = (
        bool(meta.get("raster"))
        or bool(native.get("hidden"))
        or bool(meta.get("jbig2_lossy_substitution_risk"))
        or is_vector_drawing
    )
    public_metrics = {k: v for k, v in raw_metrics.items() if v is not None}
    return TrustAssessment(
        trustworthy=(not suspicious) and (not blocked_by_layer),
        suspicious_text_layer=suspicious,
        score=score,
        failed_gates=failed,
        metrics=public_metrics,
    )


__all__ = [
    "DEFAULT_TRUST_SIGNALS",
    "MAX_R_ACTUAL",
    "MAX_R_BAD",
    "MAX_R_GHOST",
    "MAX_R_GLUED",
    "MAX_R_INK",
    "MAX_R_LAT1",
    "MAX_R_MIXED",
    "MAX_R_OCC",
    "MAX_R_TYPE3",
    "MAX_R_UNMAP",
    "MAX_R_VOWEL",
    "MAX_R_WIDTH",
    "MIN_R_BG_RU",
    "MIN_R_VOWEL",
    "TRUST_SCORE_MIN",
    "TrustAssessment",
    "TrustPolicy",
    "TrustSignal",
    "text_layer_trustworthy",
]
