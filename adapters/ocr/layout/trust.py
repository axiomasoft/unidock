"""Twelve hard trust gates (G0-G11) and weighted score for native PDF text layers."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import math
import re
from typing import Any

# Neutral high-frequency Russian Cyrillic bigrams for mojibake / encoding sanity (G9).
_RU_COMMON_BIGRAMS = frozenset({
    "ст", "но", "ен", "то", "на", "ов", "ни", "ра", "во", "ко",
    "ро", "по", "не", "ре", "ос", "та", "ер", "ор", "ли", "ол",
    "ал", "ан", "ит", "ел", "ом", "пр", "ес", "от", "ис", "те",
    "ат", "ин", "ла", "ка", "ед", "ле", "ар", "ва", "де", "со",
    "тр", "ег", "ве", "се", "го", "он", "из", "ие", "ил", "ны",
    "ти", "до", "ия", "ет", "об", "ая", "од", "ок", "ри", "ем",
    "ло", "им", "ик", "ак", "аз", "ме", "ой", "ди", "ив", "мо",
    "ск", "ки", "за", "ви", "ей", "ми", "яв", "уч", "еж", "тв",
    "пе", "сл", "да", "пр", "кр", "вс", "ча", "ул", "ум", "бу",
    "ма", "ут", "ры", "лы", "бы", "ги", "ач", "ич", "ам", "см",
    "аг", "аб", "еб", "ек", "ец", "уп", "ур", "ус", "ые", "ый",
    "ой", "ть", "ся", "ся", "нь", "ль", "чт", "гд", "же", "ли",
    "му", "ну", "ту", "ху", "цу", "чу", "шу", "щ", "ья", "ье",
    "ий", "ящ", "ую", "ющ", "ащ", "ог", "ав", "ев", "ип", "оп",
    "гр", "др", "ж", "зн", "зм", "зд", "иж", "й ", "кл", "кн",
    "лг", "лн", "мп", "нг", "нд", "нз", "нк", "нн", "нс", "нт",
    "нц", "пл", "пп", "пт", "рж", "рк", "рм", "рн", "рс", "рт",
    "рх", "рч", "св", "сп", "сс", "сч", "тн", "тп", "тс", "тт",
    "ук", "ул", "уг", "уб", "уд", "уж", "уй", "ун", "уо", "уф",
    "ух", "фл", "фр", "фт", "хл", "хн", "хр", "цв", "це", "ци",
    "цо", "чн", "шн", "шт", "щн", "эв", "эк", "эл", "эм", "эн",
    "эп", "эр", "эс", "эт", "юг", "юж", "юр", "ют", "ям", "ян",
    "яр", "яс", "ят", "бо", "бъ", "вк", "вл", "вн", "вр", "вы",
    "га", "гл", "гн", "гу", "ду", "дн", "дл", "еп", "еф", "жн",
    "жи", "за", "зв", "зе", "зи", "зо", "зу", "иб", "иг", "ид",
    "ий", "ил", "ир", "иф", "их", "йс", "ку", "кв", "кс", "кт",
    "лу", "лю", "ля", "мн", "мы", "нж", "ня", "оа", "ое", "оз",
    "ои", "ож", "ол", "он", "ос", "оу", "оф", "ох", "оц", "оч",
    "па", "пи", "по", "пу", "пы", "пя", "рд", "ру", "ря", "са",
    "си", "су", "сы", "тя", "уе", "уи", "уш", "фа", "фе", "фи",
    "фо", "ха", "хи", "хо", "ца", "чи", "ша", "ше", "ши", "шо",
    "ща", "ще", "щи", "эз", "юб", "юд", "юк", "юн", "юп", "юс",
    "яд", "як", "ял", "яп", "яч", "ац", "бе", "би", "бл", "бр",
    "вя", "гк", "гм", "дв", "дз", "дк", "дм", "дс", "еа", "ев",
    "ег", "еж", "ез", "еи", "ей", "ек", "ем", "ео", "еф", "ех",
    "еш", "ещ", "ея", "жд", "же", "жз", "жм", "за", "зл", "зр",
    "зы", "иа", "ие", "ий", "им", "ис", "иу", "их", "иш", "ищ",
    "йк", "йн", "йт", "ка", "ке", "кп", "кр", "кс", "кц", "лв",
    "лж", "лк", "лм", "ло", "лп", "лч", "лш", "лю", "мв", "мг",
    "мк", "мл", "мм", "мо", "мс", "мт", "нб", "нд", "не", "нз",
    "нл", "нп", "нр", "нф", "нч", "нш", "оа", "об", "ов", "од",
    "ок", "ом", "оп", "ор", "от", "ош", "ощ", "па", "пд", "пк",
    "пм", "пн", "по", "пс", "пф", "пц", "пч", "ра", "рб", "рв",
    "рг", "рз", "рк", "рл", "ро", "рп", "рш", "рщ", "са", "сг",
    "сд", "сж", "ск", "см", "сн", "со", "ср", "ст", "сф", "сх",
    "тб", "тв", "тг", "тд", "тк", "тл", "тм", "то", "тр", "тх",
    "тч", "тш", "ув", "уг", "уе", "уз", "ул", "ум", "ун", "уо",
    "уп", "ур", "ус", "ут", "фв", "фг", "фз", "фи", "фк", "фм",
    "фн", "фо", "фс", "хб", "хв", "хг", "хд", "хе", "хз", "хи",
    "хк", "хм", "хо", "хп", "хс", "хт", "ху", "цг", "цк", "цм",
    "цн", "цр", "чв", "че", "чк", "чл", "чм", "чп", "чр", "чс",
    "чт", "чу", "шв", "шк", "шл", "шм", "шп", "шр", "щг", "ще",
    "щк", "щп", "щу", "ыв", "ыг", "ыд", "ыж", "ыз", "ый", "ык",
    "ыл", "ым", "ын", "ып", "ыр", "ыс", "ыт", "ых", "ыч", "ыш",
    "ьб", "ьв", "ьг", "ьд", "ьж", "ьз", "ьк", "ьл", "ьм", "ьн",
    "ьо", "ьп", "ьр", "ьс", "ьт", "ьф", "ьх", "ьц", "ьч", "ьш",
    "ьщ", "ья", "ье", "ьи", "ью", "юг", "юл", "юм", "юр", "яб",
    "яв", "яг", "яз", "яй", "ян", "яс", "яф", "ях",
})

_RU_VOWELS = frozenset("аеёиоуыэюя")
_EN_VOWELS = frozenset("aeiouy")
_RU_LETTERS = frozenset("абвгдеёжзийклмнопрстуфхцчшщъыьэюя")
_LAT1_MOJIBAKE = frozenset("ÀÁÂÃÄÅÆÇÈÉÊËÌÍÎÏÐÑÒÓÔÕÖØÙÚÛÜÝÞßàáâãäåæçèéêëìíîïðñòóôõöøùúûüýþÿ")
_TECH_SPLIT_RE = re.compile(r"[\s\-_/,:;()\[\]{}]+")

# Minimum thresholds for hard gates G0-G11.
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
        1
        for ch in text
        if ch == "\ufffd"
        or "\ue000" <= ch <= "\uf8ff"
        or (ord(ch) < 0x20 and ch not in "\n\r\t")
    )
    return bad / len(text)


def _compute_r_mixed(text: str) -> float:
    # Split technical hyphenated/slashed tokens before checking intra-word script mixing.
    tokens = [t for t in _TECH_SPLIT_RE.split(text) if len(t) >= 3]
    alpha_tokens = [t for t in tokens if any(_is_cyr(c) or _is_lat(c) for c in t)]
    if not alpha_tokens:
        return 0.0
    mixed_count = 0
    for tok in alpha_tokens:
        # Ignore compact alphanumeric dimension/unit tokens such as "4x1" or "16A".
        letters = [c for c in tok if _is_cyr(c) or _is_lat(c)]
        digits = [c for c in tok if c.isdigit()]
        if digits and len(letters) <= 2:
            continue
        has_cyr = any(_is_cyr(c) for c in letters)
        has_lat = any(_is_lat(c) for c in letters)
        if has_cyr and has_lat:
            mixed_count += 1
    return mixed_count / len(alpha_tokens)


def _compute_r_lat1(text: str) -> float:
    non_ws = [c for c in text if not c.isspace()]
    if not non_ws:
        return 0.0
    hits = sum(1 for c in non_ws if c in _LAT1_MOJIBAKE)
    return hits / len(non_ws)


def _detect_caesar_shift(text: str, explicit_shift: int | None) -> int:
    if explicit_shift is not None:
        return int(explicit_shift)
    # Never auto-correct CMap; only detect suspicious ASCII punctuation shifts.
    words = [w for w in text.split() if len(w) >= 4]
    if len(words) < 5:
        return 0
    shifted = sum(
        1 for w in words if sum(1 for c in w if 0x21 <= ord(c) <= 0x40 and not c.isdigit()) >= len(w) * 0.6
    )
    if shifted / len(words) >= 0.45:
        return 29
    return 0


def _compute_r_vowel(text: str) -> float | None:
    letters = [c.lower() for c in text if _is_cyr(c) or _is_lat(c)]
    if len(letters) < 20:
        return None
    vowels = sum(1 for c in letters if c in _RU_VOWELS or c in _EN_VOWELS)
    return vowels / len(letters)


def _compute_r_bg_ru(text: str) -> float | None:
    low = text.lower()
    bigrams = [
        low[i : i + 2]
        for i in range(len(low) - 1)
        if low[i] in _RU_LETTERS and low[i + 1] in _RU_LETTERS
    ]
    if len(bigrams) < 25:
        return None
    known = sum(1 for bg in bigrams if bg in _RU_COMMON_BIGRAMS)
    return known / len(bigrams)


def _compute_r_glued(text: str) -> float:
    tokens = [t for t in _TECH_SPLIT_RE.split(text) if t]
    if not tokens:
        return 0.0
    glued = sum(1 for t in tokens if len(t) >= 28 and sum(c.isalpha() for c in t) >= 24)
    return glued / len(tokens)


def _compute_r_ink(meta: dict[str, Any], thumb: Any | None) -> float:
    native = meta.get("native") or {}
    if "r_ink" in native and native["r_ink"] is not None:
        return float(native["r_ink"])
    ink = meta.get("ink_check")
    if isinstance(ink, dict) and "mismatch_ratio" in ink:
        return float(ink["mismatch_ratio"])
    visible = (native.get("visible") or "").strip()
    if not visible or thumb is None:
        return 0.0
    hist = thumb.convert("L").histogram()
    dark = sum(hist[:245])
    # If there is substantial text and non-blank raster, compare rough ink presence.
    if dark == 0:
        return 0.0
    glyphs = native.get("glyphs") or []
    if not glyphs:
        return 0.0
    # When glyph boxes are provided, check fraction of non-space boxes with zero ink.
    checked = 0
    empty = 0
    gray = thumb.convert("L")
    tw, th = gray.size
    for g in glyphs[:128]:
        box = g.get("px") if isinstance(g, dict) else None
        ch = (g.get("text") if isinstance(g, dict) else "") or ""
        if not box or len(box) != 4 or not ch.strip():
            continue
        x0, y0, x1, y1 = [int(v) for v in box]
        x0, y0 = max(0, x0), max(0, y0)
        x1, y1 = min(tw, max(x0 + 1, x1)), min(th, max(y0 + 1, y1))
        crop_hist = gray.crop((x0, y0, x1, y1)).histogram()
        checked += 1
        if sum(crop_hist[:245]) == 0:
            empty += 1
    return (empty / checked) if checked > 0 else 0.0


def text_layer_trustworthy(
    meta: dict[str, Any],
    thumb: Any | None = None,
    *,
    is_vector_drawing: bool = False,
) -> TrustAssessment:
    """Evaluate hard gates G0-G11 and weighted score S >= 0.88 on a PDF page text layer."""
    native = meta.get("native") or {}
    visible = native.get("visible") or ""
    stripped = visible.strip()
    if not stripped:
        return TrustAssessment(
            trustworthy=False,
            suspicious_text_layer=False,
            score=0.0,
            failed_gates=(),
            metrics={},
        )

    r_unmap = float(native.get("r_unmap", 0.0))
    numeric_unmap = int(native.get("numeric_unmap", 0))
    r_bad = max(float(native.get("r_bad", 0.0)), _compute_r_bad(visible))
    r_type3 = float(native.get("r_type3", 0.0))
    r_occ = float(native.get("r_occ", 0.0))
    r_ghost = float(native.get("r_ghost", 0.0))
    r_actual = float(native.get("r_actual", 0.0))
    r_ink = _compute_r_ink(meta, thumb)
    r_mixed = float(native["r_mixed"]) if "r_mixed" in native else _compute_r_mixed(visible)
    r_lat1 = float(native["r_lat1"]) if "r_lat1" in native else _compute_r_lat1(visible)
    d_shift = _detect_caesar_shift(visible, native.get("d_shift"))
    r_vowel = float(native["r_vowel"]) if "r_vowel" in native else _compute_r_vowel(visible)
    r_bg_ru = float(native["r_bg_ru"]) if "r_bg_ru" in native else _compute_r_bg_ru(visible)
    r_width = float(native.get("r_width", 0.0))
    r_glued = float(native["r_glued"]) if "r_glued" in native else _compute_r_glued(visible)

    failed: list[str] = []
    if r_unmap > MAX_R_UNMAP or numeric_unmap > 0:
        failed.append("G0")
    if r_bad > MAX_R_BAD:
        failed.append("G1")
    if r_type3 > MAX_R_TYPE3:
        failed.append("G2")
    if r_occ > MAX_R_OCC or r_ghost > MAX_R_GHOST or r_actual > MAX_R_ACTUAL:
        failed.append("G3")
    if r_ink > MAX_R_INK:
        failed.append("G4")
    if r_mixed > MAX_R_MIXED:
        failed.append("G5")
    if r_lat1 > MAX_R_LAT1:
        failed.append("G6")
    if d_shift != 0:
        failed.append("G7")
    if r_vowel is not None and not (MIN_R_VOWEL <= r_vowel <= MAX_R_VOWEL):
        failed.append("G8")
    if r_bg_ru is not None and r_bg_ru < MIN_R_BG_RU:
        failed.append("G9")
    if r_width > MAX_R_WIDTH:
        failed.append("G10")
    if r_glued > MAX_R_GLUED:
        failed.append("G11")

    # Weighted trust score S in [0, 1].
    bg_term = r_bg_ru if r_bg_ru is not None else 0.92
    vowel_term = 1.0 if r_vowel is None else max(0.0, 1.0 - abs(r_vowel - 0.42) * 1.4)
    score = (
        0.22 * (1.0 - min(1.0, r_unmap * 20.0))
        + 0.18 * (1.0 - min(1.0, r_bad * 20.0))
        + 0.12 * (1.0 - min(1.0, r_type3 * 5.0))
        + 0.12 * (1.0 - min(1.0, r_ink * 3.0))
        + 0.08 * (1.0 - min(1.0, r_mixed * 10.0))
        + 0.08 * (1.0 - min(1.0, r_lat1 * 8.0))
        + 0.08 * min(1.0, bg_term / 0.85)
        + 0.06 * vowel_term
        + 0.06 * (1.0 - min(1.0, r_glued * 6.0))
    )
    score = max(0.0, min(1.0, score))
    if not math.isfinite(score):
        score = 0.0

    suspicious = bool(failed) or score < TRUST_SCORE_MIN
    blocked_by_layer = (
        bool(meta.get("raster"))
        or bool(native.get("hidden"))
        or bool(meta.get("jbig2_lossy_substitution_risk"))
        or is_vector_drawing
    )
    trustworthy = (not suspicious) and (not blocked_by_layer)
    metrics: dict[str, float] = {
        "r_unmap": r_unmap,
        "r_bad": r_bad,
        "r_type3": r_type3,
        "r_occ": r_occ,
        "r_ghost": r_ghost,
        "r_actual": r_actual,
        "r_ink": r_ink,
        "r_mixed": r_mixed,
        "r_lat1": r_lat1,
        "d_shift": float(d_shift),
        "r_width": r_width,
        "r_glued": r_glued,
    }
    if r_vowel is not None:
        metrics["r_vowel"] = r_vowel
    if r_bg_ru is not None:
        metrics["r_bg_ru"] = r_bg_ru

    return TrustAssessment(
        trustworthy=trustworthy,
        suspicious_text_layer=suspicious,
        score=score,
        failed_gates=tuple(failed),
        metrics=metrics,
    )
