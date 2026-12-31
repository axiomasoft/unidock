"""Unified ReadingArbiter returning ArbitratedReading with explicit VerificationReceipt."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from typing import Any

from adapters.common.numeric import classify_value_state
from adapters.common.text import normalize_whitespace
from adapters.ocr.arbitration.config import ArbitrationPolicy, ColumnCasePolicy
from adapters.ocr.contracts import (
    ArbitratedReading,
    ObservationWireCodec,
    VerificationReceipt,
)

_BORDER_NOISE_CHARS = frozenset("|[]()!^")
_INLINE_DASH_NUM_RE = re.compile(r" - (\d)")
_DEFAULT_ARBITRATION_POLICY = ArbitrationPolicy()
_DEFAULT_COLUMN_CASE_POLICY = ColumnCasePolicy()


def _retry_fixes_numeric(base_text: str, retry_text: str) -> bool:
    b_state, b_is_num, _ = classify_value_state(base_text)
    _r_state, r_is_num, _ = classify_value_state(retry_text)
    if r_is_num and not b_is_num and b_state != "absent":
        return True
    if not (b_is_num and r_is_num):
        return False
    if ("," not in base_text and "." not in base_text) and ("," in retry_text or "." in retry_text):
        return True
    b_digits = "".join(ch for ch in base_text if ch.isdigit())
    r_digits = "".join(ch for ch in retry_text if ch.isdigit())
    same_sep = ("," in base_text and "," in retry_text) or ("." in base_text and "." in retry_text)
    return same_sep and len(b_digits) == len(r_digits) + 1 and b_digits.endswith("1") and b_digits[:-1] == r_digits


def _retry_separates_inline_dash(base_text: str, retry_text: str) -> bool:
    """Return True when retry cleanly separates an inline dash from a following digit."""
    if not base_text or not retry_text or base_text == retry_text or " - " not in retry_text:
        return False
    return _INLINE_DASH_NUM_RE.sub(r" -\1", retry_text) == base_text


def should_prefer_retry(
    base_text: str,
    retry_text: str,
    ocr_text: str = "",
    *,
    noise_chars: frozenset[str] = _BORDER_NOISE_CHARS,
) -> bool:
    """Return True when a border-stripped cell retry cleanly fixes noise, decimal, '?' or disagreement."""
    b, r = (base_text or "").strip(), (retry_text or "").strip()
    if not r or r == b:
        return False
    if not b:
        return any(ch.isalnum() for ch in r)
    if len(b) > 25 and len(r) < 0.5 * len(b):
        return False
    b_noise = sum(1 for ch in b if ch in noise_chars)
    r_noise = sum(1 for ch in r if ch in noise_chars)
    if b_noise > r_noise and any(ch.isalnum() for ch in r):
        return True
    if _retry_fixes_numeric(b, r):
        return True
    if _retry_separates_inline_dash(b, r):
        return True
    if ("?" in b and "?" not in r) or ("\n" in b and len(b) <= 5 and "\n" not in r and len(r) <= 4):
        return True
    o = (ocr_text or "").strip()
    return bool(o and b != o and r == o)


def _reading_text(rd: Mapping[str, Any] | None) -> str:
    return str((rd or {}).get("text") or "").strip()


def _reading_conf(rd: Mapping[str, Any] | None) -> float:
    if not isinstance(rd, Mapping):
        return 0.0
    ctc = rd.get("ctc_stats")
    if isinstance(ctc, Mapping) and ctc.get("mean_confidence") is not None:
        return float(ctc["mean_confidence"])
    if rd.get("confidence") is not None:
        return float(rd["confidence"])
    return 0.0


def winning_word_confs(cell: Mapping[str, Any], word_confs: Mapping[int, float]) -> list[float]:
    """Return normalized word confidences for the winning reading, avoiding 72-DPI 'ocr' poison."""
    readings = cell.get("readings") or {}
    res = cell.get("resolution") if isinstance(cell.get("resolution"), Mapping) else None
    winner = res.get("winner") if res else None
    if isinstance(winner, str) and isinstance(readings.get(winner), Mapping):
        wids = readings[winner].get("words") or ()
        if wids:
            vals = [word_confs[w] for w in wids if w in word_confs]
            if vals:
                return vals
    non_ocr = [k for k in readings if k != "ocr"]
    for key in ([winner] if isinstance(winner, str) else []) + non_ocr + (["ocr"] if "ocr" in readings else []):
        rd = readings.get(key) if key else None
        if not isinstance(rd, Mapping):
            continue
        vals = [word_confs[w] for w in (rd.get("words") or ()) if w in word_confs]
        if vals:
            return vals
    return []


class ReadingArbiter:
    """Single source of truth choosing the winning reading and conflict resolution status."""

    def __init__(self, policy: ArbitrationPolicy = _DEFAULT_ARBITRATION_POLICY) -> None:
        self.policy = policy

    def _try_verified_symbol(
        self,
        merged: Mapping[str, dict[str, Any]],
        attempts: Mapping[str, Any],
        base_key: str,
        base_text: str,
        raw_conflict: bool,
        alts: tuple[str, ...],
    ) -> ArbitratedReading | None:
        cand = merged.get("cell_symbol")
        att = attempts.get("cell_symbol") if isinstance(attempts.get("cell_symbol"), Mapping) else None
        cand_text = _reading_text(cand)
        if not (cand_text and att and att.get("verified") is True):
            return None
        if len(base_text) > self.policy.symbol_long_base_chars and len(
            cand_text
        ) < self.policy.symbol_min_len_ratio * len(base_text):
            return None
        conf = float(att.get("conf", _reading_conf(cand) or 0.9))
        receipt = VerificationReceipt(
            verifier=str(att.get("kind") or "cell_symbol"),
            verified=True,
            reason="verified_symbol_repair",
            before_text=base_text,
            after_text=cand_text,
            confidence=conf,
        )
        vstate, _is_num, _val = classify_value_state(cand_text)
        return ArbitratedReading(
            winner="cell_symbol",
            text=cand_text,
            method="verified_repair",
            resolved_conflict=True,
            raw_conflict=raw_conflict,
            value_state=vstate,
            confidence=conf,
            receipt=receipt,
            alternatives=alts,
        )

    def _try_verified_multi_voice(
        self,
        merged: Mapping[str, dict[str, Any]],
        base_text: str,
        raw_conflict: bool,
        alts: tuple[str, ...],
    ) -> ArbitratedReading | None:
        v6 = merged.get("pp_ocrv6_num")
        esl = merged.get("eslav")
        if not (isinstance(v6, Mapping) and isinstance(esl, Mapping)):
            return None
        from adapters.ocr.verification.symbol_probes.second_voice import prefer_numeric_consensus

        v6_txt = _reading_text(v6)
        esl_txt = _reading_text(esl)
        v6_ctc = v6.get("ctc_stats") if isinstance(v6.get("ctc_stats"), Mapping) else None
        esl_ctc = esl.get("ctc_stats") if isinstance(esl.get("ctc_stats"), Mapping) else None
        cand, meta = prefer_numeric_consensus(base_text, esl_txt, dict(esl_ctc or {}), v6_txt, dict(v6_ctc or {}))
        if cand is None or meta is None:
            return None
        rc = meta.get("receipt") or {}
        receipt = VerificationReceipt(
            verifier="pp_ocrv6_num_consensus",
            verified=True,
            reason=str(rc.get("reason") or "dual_onnx_consensus"),
            before_text=base_text,
            after_text=cand,
            confidence=float(meta["conf"]),
            evidence=dict(rc.get("evidence") or {}),
        )
        vstate, _is_num, _val = classify_value_state(cand)
        return ArbitratedReading(
            winner="pp_ocrv6_num",
            text=cand,
            method="verified_repair",
            resolved_conflict=True,
            raw_conflict=raw_conflict,
            value_state=vstate,
            confidence=float(meta["conf"]),
            receipt=receipt,
            alternatives=alts,
        )

    def _try_verified_eslav(
        self,
        merged: Mapping[str, dict[str, Any]],
        base_text: str,
        raw_conflict: bool,
        alts: tuple[str, ...],
    ) -> ArbitratedReading | None:
        cand = merged.get("eslav")
        cand_text = _reading_text(cand)
        ctc = (cand or {}).get("ctc_stats") if isinstance(cand, Mapping) else None
        if not (cand_text and isinstance(ctc, Mapping) and "?" in base_text and "?" not in cand_text):
            return None
        conf = float(ctc.get("mean_confidence", 0.0))
        margin = float(ctc.get("min_margin", 0.0))
        if conf < self.policy.eslav_min_conf or margin < self.policy.eslav_min_margin:
            return None
        if len(base_text.splitlines()) != len(cand_text.splitlines()):
            return None
        if len(cand_text) < max(1, int(self.policy.eslav_min_len_ratio * len(base_text))):
            return None
        receipt = VerificationReceipt(
            verifier="eslav_second_voice",
            verified=True,
            reason="ctc_margin_ok",
            before_text=base_text,
            after_text=cand_text,
            confidence=conf,
            evidence={"min_margin": margin},
        )
        vstate, _is_num, _val = classify_value_state(cand_text)
        return ArbitratedReading(
            winner="eslav",
            text=cand_text,
            method="verified_repair",
            resolved_conflict=True,
            raw_conflict=raw_conflict,
            value_state=vstate,
            confidence=conf,
            receipt=receipt,
            alternatives=alts,
        )

    def _try_clean_retry(
        self,
        merged: Mapping[str, dict[str, Any]],
        attempts: Mapping[str, Any],
        base_text: str,
        ocr_text: str,
        raw_conflict: bool,
        alts: tuple[str, ...],
    ) -> ArbitratedReading | None:
        for rkey in ("cell_line", "cell_block"):
            cand = merged.get(rkey)
            if cand is None:
                continue
            att = attempts.get(rkey) if isinstance(attempts.get(rkey), Mapping) else None
            if att is not None and att.get("status") not in (None, "read"):
                continue
            cand_text = _reading_text(cand)
            if (
                raw_conflict
                and base_text
                and cand_text
                and normalize_whitespace(cand_text) == normalize_whitespace(base_text)
            ):
                other_non_ocr = any(
                    k not in ("ocr", rkey)
                    and normalize_whitespace(_reading_text(v)) not in ("", normalize_whitespace(base_text))
                    for k, v in merged.items()
                    if isinstance(v, Mapping) and k != "prepared"
                )
                if not other_non_ocr:
                    receipt = VerificationReceipt(
                        verifier=rkey,
                        verified=True,
                        reason="retry_confirmed_prepared",
                        before_text=base_text,
                        after_text=base_text,
                        confidence=_reading_conf(cand),
                    )
                    vstate, _is_num, _val = classify_value_state(base_text)
                    return ArbitratedReading(
                        winner=rkey,
                        text=base_text,
                        method="retry_confirmed",
                        resolved_conflict=True,
                        raw_conflict=True,
                        value_state=vstate,
                        confidence=_reading_conf(cand),
                        receipt=receipt,
                        alternatives=alts,
                    )
            if not should_prefer_retry(base_text, cand_text, ocr_text, noise_chars=self.policy.border_noise_chars):
                continue
            receipt = VerificationReceipt(
                verifier=rkey,
                verified=True,
                reason="clean_retry_promotion",
                before_text=base_text,
                after_text=cand_text,
                confidence=_reading_conf(cand),
            )
            vstate, _is_num, _val = classify_value_state(cand_text)
            return ArbitratedReading(
                winner=rkey,
                text=cand_text,
                method="clean_retry_promotion",
                resolved_conflict=True,
                raw_conflict=raw_conflict,
                value_state=vstate,
                confidence=_reading_conf(cand),
                receipt=receipt,
                alternatives=alts,
            )
        return None

    def arbitrate(self, cell_row: Mapping[str, Any]) -> ArbitratedReading:
        """Select winning reading and emit conflict/resolution metadata for a cell record."""
        merged = ObservationWireCodec.merged_cell_readings(cell_row)
        if not merged:
            fallback = str(cell_row.get("text") or cell_row.get("combined") or "").strip()
            vstate = str(cell_row.get("value_state") or ("empty" if not fallback else "present"))
            return ArbitratedReading(None, fallback, "empty" if not fallback else "fallback", False, False, vstate)
        raw_attempts = cell_row.get("attempts")
        attempts: Mapping[str, Any] = raw_attempts if isinstance(raw_attempts, Mapping) else {}
        base_key = "prepared" if "prepared" in merged else ("ocr" if "ocr" in merged else next(iter(merged)))
        base_text = _reading_text(merged.get(base_key))
        ocr_text = _reading_text(merged.get("ocr"))
        distinct = tuple(dict.fromkeys(_reading_text(r) for r in merged.values() if _reading_text(r)))
        raw_conflict = len(distinct) > 1

        sym = self._try_verified_symbol(merged, attempts, base_key, base_text, raw_conflict, distinct)
        if sym is not None:
            return sym
        mv = self._try_verified_multi_voice(merged, base_text, raw_conflict, distinct)
        if mv is not None:
            return mv
        esl = self._try_verified_eslav(merged, base_text, raw_conflict, distinct)
        if esl is not None:
            return esl
        ret = self._try_clean_retry(merged, attempts, base_text, ocr_text, raw_conflict, distinct)
        if ret is not None:
            return ret

        winner_text = base_text or (distinct[0] if distinct else "")
        vstate, _is_num, _val = classify_value_state(winner_text)
        method = "base_disagreement" if raw_conflict else "unanimous"
        return ArbitratedReading(
            winner=base_key,
            text=winner_text,
            method=method,
            resolved_conflict=False,
            raw_conflict=raw_conflict,
            value_state=vstate,
            confidence=_reading_conf(merged.get(base_key)),
            alternatives=distinct,
        )


def reconcile_column_base_case(
    cells: Sequence[dict[str, Any]],
    *,
    policy: ColumnCasePolicy = _DEFAULT_COLUMN_CASE_POLICY,
    arbiter: ReadingArbiter | None = None,
) -> int:
    """Align single uppercase letter cells to dominant lowercase+superscript siblings in the same column."""
    arb = arbiter or ReadingArbiter()
    by_col: dict[int, list[tuple[dict[str, Any], ArbitratedReading]]] = defaultdict(list)
    for cell in cells:
        cols = list(cell.get("columns") or ())
        if len(cols) != 2 or int(cols[1]) - int(cols[0]) != 1:
            continue
        res = arb.arbitrate(cell)
        if res.text.strip():
            by_col[int(cols[0])].append((cell, res))

    updated = 0
    for c0, items in by_col.items():
        if len(items) < policy.min_matching_siblings:
            continue
        base_counts: Counter[str] = Counter()
        for _cell, res in items:
            txt = res.text.strip()
            if len(txt) == 2 and txt[0].isalpha() and txt[0].islower() and txt[1] in policy.supers_chars:
                base_counts[txt[0]] += 1
        if not base_counts:
            continue
        base_ch, cnt = base_counts.most_common(1)[0]
        if cnt < policy.min_matching_siblings or (cnt / len(items)) < policy.min_sibling_ratio:
            continue
        for cell, res in items:
            txt = res.text.strip()
            if not (len(txt) == 1 and txt.isupper() and txt.lower() == base_ch):
                continue
            readings = cell.setdefault("readings", {})
            win_rd = readings.get(res.winner) if res.winner else None
            win_words = list(win_rd.get("words") or ()) if isinstance(win_rd, Mapping) else []
            receipt = VerificationReceipt(
                verifier="column_base_case_consensus",
                verified=True,
                reason="superscript_sibling_case_aligned",
                before_text=txt,
                after_text=base_ch,
                confidence=0.95,
                evidence={"column": c0, "matching_siblings": cnt, "column_nonempty": len(items)},
            )
            readings["cell_symbol"] = {"words": win_words, "text": base_ch}
            cell.setdefault("attempts", {})["cell_symbol"] = {
                "status": "read",
                "kind": "column_base_case_consensus",
                "verified": True,
                "conf": 0.95,
                "receipt": receipt.to_dict(),
            }
            updated += 1
    return updated


__all__ = ["ReadingArbiter", "reconcile_column_base_case", "should_prefer_retry", "winning_word_confs"]
