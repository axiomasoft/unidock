"""GLiNER2/LiteRT extractor adapter (`<= 12` labels/pass), Grounded Verifier, and GOST stamps."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from adapters.extensions.base import DomainBlock

from extensions.tz.engine.aho_dfa import AhoCorasickMatcher, UnicodeTableDfa

MAX_GLINER_LABELS_PER_PASS = 12


@dataclass(frozen=True)
class ExtractedSpan:
    label: str
    text: str
    start: int
    end: int
    confidence: float
    backend: str


class Gliner2Extractor:
    """Adapter for `GLiNER2` / `GLiNER2.5-Multi-LiteRT` (ONNX INT8 / LiteRT, `<= 12` labels/pass).

    Uses exact `text[start:end]` slicing. Falls back deterministically to Aho-Corasick +
    Unicode-DFA span extraction when external runtime binaries/weights are absent offline.
    """

    def __init__(
        self,
        lexicon: Mapping[str, Any],
        dfa: UnicodeTableDfa,
        *,
        model_id: str = "GLiNER2.5-Multi-LiteRT",
        runtime: str = "onnx_int8",
        model_path: str | None = None,
    ) -> None:
        self.model_id = model_id
        self.runtime = runtime
        self.model_path = model_path
        self._gliner: Any | None = None
        self._equipment_matcher = AhoCorasickMatcher(lexicon.get("equipment_tokens") or ())
        self._rating_prefixes = tuple(str(p).casefold() for p in (lexicon.get("rating_prefixes") or ()))
        self._dfa = dfa

        if model_path:
            try:
                from gliner import GLiNER  # type: ignore[import-not-found]

                self._gliner = GLiNER.from_pretrained(model_path)
            except Exception:
                self._gliner = None

    @property
    def backend(self) -> str:
        return f"gliner2_{self.runtime}" if self._gliner is not None else "offline_aho_unicode_dfa"

    def extract(self, text: str, label_groups: Sequence[Sequence[str]]) -> list[ExtractedSpan]:
        if not text:
            return []
        for group in label_groups:
            if len(group) > MAX_GLINER_LABELS_PER_PASS:
                raise ValueError(
                    f"gliner_label_limit_exceeded:{len(group)}>{MAX_GLINER_LABELS_PER_PASS}"
                )
        if self._gliner is not None:
            spans: list[ExtractedSpan] = []
            for group in label_groups:
                preds = self._gliner.predict_entities(text, list(group))
                for p in preds:
                    s, e = int(p["start"]), int(p["end"])
                    if 0 <= s < e <= len(text):
                        spans.append(
                            ExtractedSpan(
                                label=str(p["label"]),
                                text=text[s:e],
                                start=s,
                                end=e,
                                confidence=float(p.get("score", 0.5)),
                                backend=self.backend,
                            )
                        )
            return spans

        # Deterministic offline fallback using Aho-Corasick + Unicode-DFA with exact slicing.
        active_labels = {lbl for grp in label_groups for lbl in grp}
        out: list[ExtractedSpan] = []
        if "equipment" in active_labels:
            for m in self._equipment_matcher.find_all(text):
                out.append(ExtractedSpan("equipment", text[m.start : m.end], m.start, m.end, 0.85, self.backend))
        if "protection_rating" in active_labels:
            for tok in self._dfa.scan(text):
                if tok.kind == "rating_token" and tok.text.casefold().startswith(self._rating_prefixes):
                    out.append(
                        ExtractedSpan(
                            "protection_rating",
                            text[tok.start : tok.end],
                            tok.start,
                            tok.end,
                            0.9,
                            self.backend,
                        )
                    )
        return out


class GroundedVerifier:
    """Fail-closed quote verifier requiring exact `(verbatim_quote, occurrence_index, block_ref)`."""

    @staticmethod
    def verify_quote(
        claim: Mapping[str, Any],
        block_texts: Mapping[str, str],
    ) -> dict[str, Any]:
        quote = claim.get("verbatim_quote")
        block_ref = claim.get("block_ref")
        occ_idx = claim.get("occurrence_index", 0)
        if not isinstance(quote, str) or not quote or not isinstance(block_ref, str):
            return {"ok": False, "reason": "ungrounded_llm_reject", "detail": "missing_quote_or_block_ref"}
        if not isinstance(occ_idx, int) or occ_idx < 0:
            return {"ok": False, "reason": "ungrounded_llm_reject", "detail": "invalid_occurrence_index"}
        source = block_texts.get(block_ref)
        if source is None:
            return {"ok": False, "reason": "ungrounded_llm_reject", "detail": "unknown_block_ref"}

        matches: list[int] = []
        pos = 0
        while True:
            found = source.find(quote, pos)
            if found == -1:
                break
            matches.append(found)
            pos = found + 1
        if occ_idx >= len(matches):
            return {"ok": False, "reason": "ungrounded_llm_reject", "detail": "quote_not_found_at_occurrence"}
        start = matches[occ_idx]
        end = start + len(quote)
        return {
            "ok": True,
            "block_ref": block_ref,
            "occurrence_index": occ_idx,
            "start": start,
            "end": end,
            "verified_text": source[start:end],
        }


def classify_gost_stamp(
    blocks: Sequence[DomainBlock],
    lexicon: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Classifies GOST R 21.101-2026 (SPDS) and GOST 2.104-2023 (ESKD) title-block stamps."""
    stamp_defs: Mapping[str, Mapping[str, Any]] = lexicon.get("gost_stamps") or {}
    results: list[dict[str, Any]] = []
    for b in blocks:
        if b.visibility in ("hidden", "ocg_off"):
            continue
        hay = b.text.casefold()
        if b.table:
            cell_texts = [str(c.get("text", "")).casefold() for c in (b.table.get("cells") or ())]
            hay = hay + " " + " ".join(cell_texts)
        if not hay.strip():
            continue
        best_id: str | None = None
        best_score = 0
        best_sig_hits = 0
        for stamp_id, spec in stamp_defs.items():
            markers = [str(m).casefold() for m in (spec.get("markers") or ())]
            sig_markers = [str(m).casefold() for m in (spec.get("signature_markers") or ())]
            hits = sum(1 for m in markers if m in hay)
            sig_hits = sum(1 for m in sig_markers if m in hay)
            score = hits + sig_hits * 2
            if hits >= 3 and sig_hits >= 1 and score > best_score:
                best_id = stamp_id
                best_score = score
                best_sig_hits = sig_hits
        if best_id is not None:
            spec = stamp_defs[best_id]
            results.append({
                "stamp_kind": best_id,
                "standard": spec.get("standard"),
                "family": spec.get("family"),
                "page": b.page,
                "block_id": b.block_id,
                "score": best_score,
                "signature_hits": best_sig_hits,
                "source_address": b.address,
            })
    return results
