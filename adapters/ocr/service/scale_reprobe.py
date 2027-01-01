"""Bounded raster verification of short OCR readings at two smaller scales."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from itertools import groupby
from typing import TYPE_CHECKING, Any

from PIL import Image

from adapters.common.bbox import box_ioa, box_iou
from adapters.common.numeric import parse_decimal_strict
from adapters.ocr.engines import worker
from adapters.ocr.geometry.affine import bounds
from adapters.ocr.geometry.preview_scale import IsolatedLineProbe, ScaleSource, scale_source
from adapters.ocr.geometry.tiling import MIN_SMART_DPI, TARGET_CAP_HEIGHT_PX

if TYPE_CHECKING:
    from adapters.ocr.service.page_prep import PreparedPage

Word = dict[str, Any]


@dataclass(frozen=True)
class ScalePolicy:
    # Stay within the two-repeat budget used for sparse PSM 6/11 retries.
    max_words: int = 9
    max_bands: int = 2
    preview_dpi: int = 72
    confidence_floor: Decimal = Decimal("80")
    minimum_overlap: float = 0.8
    isolated: IsolatedLineProbe = IsolatedLineProbe()


@dataclass(frozen=True)
class ScaleReading:
    verified: bool
    words: tuple[Word, ...] = ()


def _confidence(word: Word) -> Decimal:
    value = parse_decimal_strict(str(word.get("confidence")), reject_ambiguous_three_digit=False)
    if value is None or value < 0 or value > 100:
        return Decimal(-1)
    return value


def _text(words: list[Word]) -> str:
    return " ".join(w["text"] for w in words)


def _target_dpi(prep: PreparedPage, policy: ScalePolicy, *, single_band: bool) -> int | None:
    threshold = policy.isolated.policy.dark_below
    rows = prep.rectified.point(lambda value: 255 if value < threshold else 0).getprojection()[1]
    heights = [sum(1 for _ in group) for occupied, group in groupby(rows) if occupied]
    if not heights or len(heights) > (1 if single_band else policy.max_bands):
        return None
    if max(heights) - min(heights) > 2 * policy.isolated.policy.edge_error_px:
        return None
    target = round(prep.dpi * TARGET_CAP_HEIGHT_PX / max(heights))
    return target if policy.preview_dpi < target < prep.dpi else None


def _observe(prep: PreparedPage, dpi: int, paragraphs: bool) -> list[Word]:
    # Both samples come directly from the rectified image. Never resize a
    # previous sample, and map each quad back using actual integer dimensions.
    width, height = prep.rectified.size
    w, h = max(1, round(width * dpi / prep.dpi)), max(1, round(height * dpi / prep.dpi))
    sample = prep.rectified.resize((w, h), Image.Resampling.BOX)
    words = worker.tesseract(sample, dpi, psm=3, paragraphs=paragraphs)
    for word in words:
        word["quad"] = [[round(x * width / w), round(y * height / h)] for x, y in word["quad"]]
    return words


def _near(a: Word, b: Word, policy: ScalePolicy) -> bool:
    return box_iou(bounds(a["quad"]), bounds(b["quad"])) >= policy.minimum_overlap


def _rejoined(primary: list[Word], candidate: list[Word], policy: ScalePolicy) -> bool:
    """A split low-confidence primary can only be joined within its original line."""
    if len(primary) < 2 or len(candidate) != 1:
        return False
    if len({(w.get("block"), w.get("paragraph"), w.get("line")) for w in primary}) != 1:
        return False
    if any(not 0 <= _confidence(w) < policy.confidence_floor for w in primary):
        return False
    boxes = [bounds(w["quad"]) for w in primary]
    if any(a[2] > b[0] for a, b in zip(boxes, boxes[1:], strict=False)):
        return False
    reading = bounds(candidate[0]["quad"])
    original = bounds([p for w in primary for p in w["quad"]])
    return (
        box_ioa(reading, original) >= policy.minimum_overlap
        and all(2 * box[1] < reading[1] + reading[3] < 2 * box[3] for box in boxes)
        and box_iou((reading[0], 0, reading[2], 1), (original[0], 0, original[2], 1)) >= policy.minimum_overlap
    )


def _verify(
    primary: list[Word], left: list[Word], right: list[Word], visible: str, policy: ScalePolicy, *, quarantined: bool
) -> ScaleReading:
    conflict = ScaleReading(False)
    if not left or len(left) != len(right) or len(left) > policy.max_words:
        return conflict
    if visible and _text(right) != visible:
        return conflict
    same_layout = len(primary) == len(right) and all(_near(a, b, policy) for a, b in zip(primary, right, strict=True))
    if not visible and not same_layout and not (quarantined and _rejoined(primary, right, policy)):
        return conflict
    accepted: list[Word] = []
    for i, (a, b) in enumerate(zip(left, right, strict=True)):
        if not a["text"].strip() or a["text"] != b["text"] or not _near(a, b, policy):
            return conflict
        weaker = min((a, b), key=_confidence)
        if _confidence(weaker) < policy.confidence_floor:
            return conflict
        if not visible and same_layout and primary[i]["text"] != b["text"]:
            original = _confidence(primary[i])
            if not 0 <= original < _confidence(weaker) or (quarantined and original >= policy.confidence_floor):
                return conflict
        # The PDF string can veto a candidate but cannot supply any word.
        quad = primary[i]["quad"] if same_layout else b["quad"]
        accepted.append(dict(b, quad=quad, confidence=weaker["confidence"]))
    return ScaleReading(True, tuple(accepted))


_DEFAULT_POLICY = ScalePolicy()


def verify_scale(
    prep: PreparedPage, words: list[Word], *, paragraphs: bool, policy: ScalePolicy = _DEFAULT_POLICY
) -> ScaleReading | None:
    """Return None outside the supported geometry, or an explicit verification result."""
    if (
        not 0 < len(words) <= policy.max_words
        or prep.turn_cw != 0
        or prep.geometry.get("rotate")
        or prep.trust.suspicious_text_layer
    ):
        return None
    source = scale_source(prep.meta)
    if source is None:
        return None
    quarantined = source == ScaleSource.QUARANTINED
    native = prep.meta["native"]
    visible = " ".join(native["visible"].split())
    if (
        not visible
        and not quarantined
        and (
            native.get("glyph_count")
            or native.get("hidden")
            or prep.dpi != MIN_SMART_DPI
            or min(map(_confidence, words)) >= policy.confidence_floor
            or not policy.isolated.measure(prep.rectified, prep.dpi).verified
        )
    ):
        return None
    target = _target_dpi(prep, policy, single_band=quarantined)
    if target is None:
        return None
    if visible and _text(words) == visible and min(map(_confidence, words)) >= policy.confidence_floor:
        decision = ScaleReading(True, tuple(words))
    else:
        left = _observe(prep, policy.preview_dpi, paragraphs)
        right = _observe(prep, target, paragraphs)
        decision = _verify(words, left, right, visible, policy, quarantined=quarantined)
    if decision.verified:
        limit = policy.isolated.policy.dark_below
        ink = prep.rectified.point(lambda value: 255 if value < limit else 0).getbbox()
        observed = bounds([point for w in decision.words for point in w["quad"]])
        if ink is None or box_iou(ink, observed) < policy.minimum_overlap:
            return ScaleReading(False)
    return decision


def _reliable_ocr_score(words: list[Word]) -> tuple[Decimal, Decimal, int]:
    mass = total = Decimal(0)
    count = 0
    for word in words:
        confidence = _confidence(word)
        characters = sum(c.isalnum() for c in word["text"])
        if confidence >= 55 and characters:
            mass += confidence * characters
            total += confidence
            count += 1
    return mass, total / max(count, 1), count


def retry_segmentation(prep: PreparedPage, words: list[Word], *, paragraphs: bool) -> list[Word]:
    """Original sparse-page PSM 6/11 retries when scale verification is not applicable."""
    if sum(1 for w in words if w["text"].strip()) >= 20:
        return words
    best_mass, _, best_count = _reliable_ocr_score(words)
    alt6 = worker.tesseract(prep.rectified, prep.dpi, psm=6, paragraphs=paragraphs)
    mass6, mean6, count6 = _reliable_ocr_score(alt6)
    if mass6 > best_mass * Decimal("1.15") and mean6 >= 60:
        words, best_mass, best_count = alt6, mass6, count6
    if best_count < 10:
        alt11 = worker.tesseract(prep.rectified, prep.dpi, psm=11, paragraphs=paragraphs)
        mass11, mean11, _ = _reliable_ocr_score(alt11)
        if mass11 > best_mass * Decimal("1.20") and mean11 >= 62:
            words = alt11
    return words
