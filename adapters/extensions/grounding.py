"""Domain-neutral grounded quote verification and span extraction primitives (zero regexes)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ExtractedSpan:
    """Exact substring span tagged by an extractor backend."""

    label: str
    text: str
    start: int
    end: int
    confidence: float
    backend: str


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
        if not isinstance(occ_idx, int) or isinstance(occ_idx, bool) or occ_idx < 0:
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
