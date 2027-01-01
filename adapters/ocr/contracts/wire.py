"""ObservationWireCodec: strict bidirectional bridge between ocr/1 and ocr/2 observation rows."""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from adapters.wire import NUMERIC

WORD_BACKED_PROFILES: frozenset[str] = frozenset({"prepared", "ocr", "cell_block", "cell_line"})
OBSERVATION_KINDS_V1: frozenset[str] = frozenset({"region", "word", "line", "table", "cell", "native", "placement"})
OBSERVATION_KINDS_V2: frozenset[str] = OBSERVATION_KINDS_V1 | frozenset({"seal"})


def _is_word_backed(profile: str, reading: Any) -> bool:
    if profile not in WORD_BACKED_PROFILES or not isinstance(reading, Mapping):
        return False
    words = reading.get("words")
    return isinstance(words, Sequence) and not isinstance(words, (str, bytes)) and len(words) > 0


def _encode_cell_v2(rec: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(rec)
    raw_readings = out.get("readings") or {}
    raw_secondary = dict(out.get("secondary_readings") or {})
    kept: dict[str, Any] = {}
    for prof, val in raw_readings.items():
        if _is_word_backed(str(prof), val):
            kept[str(prof)] = val
        elif isinstance(val, Mapping) and "text" in val:
            raw_secondary[str(prof)] = {
                "text": str(val["text"]),
                **{k: v for k, v in val.items() if k != "words" and k != "text"},
            }
    out["readings"] = kept
    if raw_secondary:
        out["secondary_readings"] = raw_secondary
    else:
        out.pop("secondary_readings", None)
    return out


def _encode_cell_v1(rec: dict[str, Any]) -> dict[str, Any]:
    out = _encode_cell_v2(rec)
    out.pop("secondary_readings", None)
    out.pop("resolution", None)
    out.pop("table_id", None)
    return out


def _remap_v1_words(
    reading: Mapping[str, Any],
    profile: str,
    word_rows: Mapping[int, int],
    encoded: Sequence[Mapping[str, Any]],
) -> list[int]:
    """Resolve references in the original row space before checking the retained profile."""
    mapped: list[int] = []
    for original in reading.get("words") or ():
        if type(original) is not int or original not in word_rows:
            raise ValueError(f"invalid_word_ref:{original}")
        current = word_rows[original]
        _check_word_ref(encoded, len(encoded) + 1, current, profile)
        mapped.append(current)
    if not mapped:
        raise ValueError("empty_word_ref")
    return mapped


def _word_fraction(value: Any, *, percent: bool) -> float:
    # The source supplies the units explicitly. A low percentage is not
    # distinguishable from a fraction by its magnitude.
    raw = str(value)
    if type(value) not in (str, int, float, Decimal) or not NUMERIC.fullmatch(raw):
        raise ValueError("word_confidence")
    confidence = Decimal(raw)
    maximum = 100 if percent else 1
    if not confidence.is_finite() or not 0 <= confidence <= maximum:
        raise ValueError("word_confidence")
    # JSON requires a number. Only convert after the decimal range check.
    return float(confidence / maximum)


class ObservationWireCodec:
    """Encodes/decodes OCR observation records across wire versions `v=1` and `v=2`."""

    @staticmethod
    def local_word_fractions(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Convert local engine percentages once, before page and cell scoring."""
        return [
            dict(row, confidence=_word_fraction(row.get("confidence"), percent=True))
            if row.get("kind") == "word"
            else row
            for row in records
        ]

    @staticmethod
    def encode_records(records: Sequence[Mapping[str, Any]], *, version: int = 2) -> list[dict[str, Any]]:
        if version not in (1, 2):
            raise ValueError(f"unsupported_observation_version:{version}")
        encoded: list[dict[str, Any]] = []
        word_rows: dict[int, int] = {}
        for original, raw in enumerate(records, 1):
            rec = dict(raw)
            kind = rec.get("kind")
            if kind == "word":
                rec["confidence"] = _word_fraction(rec.get("confidence"), percent=False)
            if version == 1:
                if kind not in OBSERVATION_KINDS_V1:
                    continue
                rec = _encode_cell_v1(rec) if kind == "cell" else copy.deepcopy(rec)
                if kind == "word":
                    word_rows[original] = len(encoded) + 1
                elif kind == "line":
                    rec["words"] = _remap_v1_words(rec, rec["profile"], word_rows, encoded)
                elif kind == "cell":
                    for profile, reading in rec["readings"].items():
                        reading["words"] = _remap_v1_words(reading, profile, word_rows, encoded)
            else:
                if kind not in OBSERVATION_KINDS_V2:
                    raise ValueError(f"unsupported_observation_kind:{kind}")
                rec = _encode_cell_v2(rec) if kind == "cell" else copy.deepcopy(rec)
            encoded.append(rec)
        return encoded

    @staticmethod
    def decode_records(records: Sequence[Mapping[str, Any]], *, version: int | None = None) -> list[dict[str, Any]]:
        """Decode `ocr/1` or `ocr/2` records into unified in-memory dicts."""
        if version is not None and version not in (1, 2):
            raise ValueError(f"unsupported_observation_version:{version}")
        decoded: list[dict[str, Any]] = []
        for raw in records:
            rec = copy.deepcopy(dict(raw))
            kind = rec.get("kind")
            allowed = OBSERVATION_KINDS_V1 if version == 1 else OBSERVATION_KINDS_V2
            if kind not in allowed:
                raise ValueError(f"unsupported_observation_kind:{kind}")
            decoded.append(rec)
        return decoded

    @staticmethod
    def merged_cell_readings(cell_obs: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
        """Return combined word-backed `readings` + `secondary_readings` without mutating input."""
        merged: dict[str, dict[str, Any]] = {}
        for k, v in (cell_obs.get("readings") or {}).items():
            if isinstance(v, Mapping):
                merged[str(k)] = dict(v)
        for k, v in (cell_obs.get("secondary_readings") or {}).items():
            if isinstance(v, Mapping) and str(k) not in merged:
                merged[str(k)] = dict(v)
        return merged

    @staticmethod
    def validate_word_refs(records: Sequence[Mapping[str, Any]]) -> None:
        """Verify every word-backed `line` and `cell` reading references prior matching `word` rows."""
        for idx, rec in enumerate(records, 1):
            kind = rec.get("kind")
            if kind == "line":
                prof = rec.get("profile")
                for wid in rec.get("words") or ():
                    _check_word_ref(records, idx, wid, prof)
            elif kind == "cell":
                for prof, rd in (rec.get("readings") or {}).items():
                    if prof not in WORD_BACKED_PROFILES:
                        raise ValueError(f"non_word_backed_profile_in_readings:{prof}")
                    wids = rd.get("words") or ()
                    if not wids:
                        raise ValueError(f"empty_words_for_profile:{prof}")
                    for wid in wids:
                        _check_word_ref(records, idx, wid, prof)


def _check_word_ref(records: Sequence[Mapping[str, Any]], cur_idx: int, wid: Any, prof: Any) -> None:
    if not isinstance(wid, int) or wid <= 0 or wid >= cur_idx:
        raise ValueError(f"invalid_word_ref:{wid}")
    target = records[wid - 1]
    if target.get("kind") != "word" or target.get("profile") != prof:
        raise ValueError(f"foreign_word_ref:{wid}:{prof}")


__all__ = [
    "OBSERVATION_KINDS_V1",
    "OBSERVATION_KINDS_V2",
    "ObservationWireCodec",
    "WORD_BACKED_PROFILES",
]
