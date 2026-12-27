"""2-stage matching (`srch_*` + 128-d USER2-small -> top-4 COMEM) with exact Decimal(prec=256)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, localcontext
from typing import Any

from adapters.extensions.embeddings import OnnxTextEncoder, dot_product
from adapters.extensions.provenance import classify_discrepancy, decimal_context_256

DOC_FAMILIES = frozenset({"VOR", "LSR", "TZ", "KS2", "KS3", "KP"})
_NUMERIC_TOL = Decimal("0.01")


def _tokenize(text: str) -> frozenset[str]:
    clean = (text or "").casefold().replace("ё", "е")
    words: list[str] = []
    buf: list[str] = []
    for ch in clean:
        if ch.isalnum():
            buf.append(ch)
        elif buf:
            words.append("".join(buf))
            buf.clear()
    if buf:
        words.append("".join(buf))
    return frozenset(words)


@dataclass(frozen=True)
class ReconcileItem:
    item_id: str
    doc_type: str
    source_rev: str
    text: str
    unit: str | None
    quantity: Decimal | None
    amount: Decimal | None
    address: dict[str, Any]
    block_key: str
    tokens: frozenset[str]
    embedding: tuple[float, ...]
    numeric_values: tuple[Decimal, ...]


@dataclass(frozen=True)
class CandidateMatch:
    left: ReconcileItem
    right: ReconcileItem
    stage1_score: float
    comem_score: float
    discrepancy: dict[str, Any]
    unit_matched: bool


def _jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _numeric_overlap(a: Sequence[Decimal], b: Sequence[Decimal]) -> float:
    """O(|a| + |b|) sorted two-pointer numeric overlap within `0.01` Decimal tolerance."""
    if not a or not b:
        return 0.0
    sorted_a = a if len(a) <= 1 or all(a[i] <= a[i + 1] for i in range(len(a) - 1)) else sorted(a)
    sorted_b = b if len(b) <= 1 or all(b[i] <= b[i + 1] for i in range(len(b) - 1)) else sorted(b)
    hits = 0
    j = 0
    nb = len(sorted_b)
    for va in sorted_a:
        lo = va - _NUMERIC_TOL
        while j < nb and sorted_b[j] < lo:
            j += 1
        if j < nb and sorted_b[j] <= va + _NUMERIC_TOL:
            hits += 1
    return hits / max(len(sorted_a), nb)


class TwoStageMatcher:
    """Retrieves top-4 candidates via lexical+128-d similarity, then reranks with COMEM logic."""

    def __init__(self, weights: Mapping[str, Any]) -> None:
        self.weights = weights
        self.encoder = OnnxTextEncoder(
            model_id=str(weights.get("encoder_model", "deepvk/USER2-small")),
            dim=int(weights.get("embedding_dim", 128)),
        )
        self.top_k = max(1, min(4, int(weights.get("top_k_stage1", 4))))
        self.min_stage1 = float(weights.get("min_stage1_score", 0.15))
        self.min_comem = float(weights.get("min_comem_score", 0.25))
        self.tolerance = Decimal(str(weights.get("decimal_tolerance", "0.01")))
        self.s1_w = weights.get("stage1_weights") or {}
        self.cm_w = weights.get("comem_weights") or {}

    def build_item(
        self,
        *,
        item_id: str,
        doc_type: str,
        source_rev: str,
        text: str,
        unit: str | None,
        quantity: Decimal | None,
        amount: Decimal | None,
        address: Mapping[str, Any],
        block_key: str,
        numeric_values: Sequence[Decimal] = (),
    ) -> ReconcileItem:
        return ReconcileItem(
            item_id=item_id,
            doc_type=doc_type,
            source_rev=source_rev,
            text=text,
            unit=unit.strip().casefold() if isinstance(unit, str) and unit.strip() else None,
            quantity=quantity,
            amount=amount,
            address=dict(address),
            block_key=block_key,
            tokens=_tokenize(text),
            embedding=self.encoder.encode(text),
            numeric_values=tuple(sorted(numeric_values)),
        )

    def stage1_candidates(
        self,
        left: ReconcileItem,
        pool: Sequence[ReconcileItem],
    ) -> list[tuple[ReconcileItem, float]]:
        wl = float(self.s1_w.get("lexical_jaccard", 0.4))
        we = float(self.s1_w.get("embedding_cosine", 0.4))
        wn = float(self.s1_w.get("numeric_overlap", 0.2))
        scored: list[tuple[ReconcileItem, float]] = []
        for cand in pool:
            lex = _jaccard(left.tokens, cand.tokens)
            # Embeddings emitted by OnnxTextEncoder are already L2-normalized unit vectors.
            emb = max(0.0, dot_product(left.embedding, cand.embedding))
            num = _numeric_overlap(left.numeric_values, cand.numeric_values)
            score = wl * lex + we * emb + wn * num
            if score >= self.min_stage1:
                scored.append((cand, round(min(1.0, score), 4)))
        scored.sort(key=lambda pair: (-pair[1], pair[0].item_id))
        return scored[: self.top_k]

    def _decimal_agreement(self, a: Decimal | None, b: Decimal | None) -> float:
        if a is None or b is None:
            return 0.0
        diff = abs(a - b)
        denom = max(abs(a), abs(b), Decimal("1"))
        return 1.0 if diff <= self.tolerance else max(0.0, 1.0 - float(diff / denom))

    def comem_rerank(
        self,
        left: ReconcileItem,
        candidates: Sequence[tuple[ReconcileItem, float]],
    ) -> CandidateMatch | None:
        if not candidates:
            return None
        ws = float(self.cm_w.get("stage1", 0.35))
        wu = float(self.cm_w.get("unit_match", 0.2))
        wq = float(self.cm_w.get("qty_agreement", 0.25))
        wa = float(self.cm_w.get("amount_agreement", 0.2))

        best: CandidateMatch | None = None
        for cand, s1 in candidates[:4]:
            unit_ok = bool(left.unit and cand.unit and left.unit == cand.unit)
            with localcontext(decimal_context_256()):
                qty_score = self._decimal_agreement(left.quantity, cand.quantity)
                amt_score = self._decimal_agreement(left.amount, cand.amount)
            comem = round(min(1.0, ws * s1 + wu * (1.0 if unit_ok else 0.0) + wq * qty_score + wa * amt_score), 4)
            if comem < self.min_comem:
                continue
            obs = left.amount if left.amount is not None else left.quantity
            rec = cand.amount if cand.amount is not None else cand.quantity
            disc = classify_discrepancy(
                obs,
                rec,
                tolerance=self.tolerance,
                extraction_confidence=Decimal(str(comem)),
                confidence_threshold=Decimal("0.5"),
                cell_state="zero" if obs == 0 else ("present" if obs is not None else "absent"),
                address=left.address,
            )
            match = CandidateMatch(
                left=left,
                right=cand,
                stage1_score=s1,
                comem_score=comem,
                discrepancy=disc,
                unit_matched=unit_ok,
            )
            if best is None or match.comem_score > best.comem_score:
                best = match
        return best
