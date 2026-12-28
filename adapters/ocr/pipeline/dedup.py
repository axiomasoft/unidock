"""Two-stage O(N) page deduplication with strict exact Decimal multiset verifier."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from adapters.ocr.pipeline.incremental import GraphLink
from adapters.ocr.pipeline.summary import PageStructuralSummary, hamming_hex, minhash_jaccard

_METHOD_SEED = "page-dedup-2stage/1"


def _method_digest(minhash_threshold: float, phash_max: int, dhash_max: int) -> str:
    payload = json.dumps(
        {
            "method": _METHOD_SEED,
            "minhash_threshold": round(minhash_threshold, 4),
            "phash_max": phash_max,
            "dhash_max": dhash_max,
        },
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def decimal_multiset_jaccard(
    a: tuple[tuple[str, int], ...],
    b: tuple[tuple[str, int], ...],
) -> tuple[int, int, Decimal]:
    """Return `(intersection_count, union_count, exact_decimal_ratio)` without float."""
    map_a = dict(a)
    map_b = dict(b)
    keys = set(map_a) | set(map_b)
    if not keys:
        return (0, 0, Decimal("1"))
    inter = 0
    union = 0
    for k in keys:
        ca = map_a.get(k, 0)
        cb = map_b.get(k, 0)
        inter += ca if ca < cb else cb
        union += ca if ca > cb else cb
    ratio = Decimal(inter) / Decimal(union) if union > 0 else Decimal("1")
    return (inter, union, ratio)


def verify_decimal_duplicate(
    canon: PageStructuralSummary,
    cand: PageStructuralSummary,
) -> tuple[bool, str, Decimal]:
    """Strict Stage-2 verifier: Decimal Jaccard == 1.00, or >= 0.98 with exact codes & total."""
    inter, union, ratio = decimal_multiset_jaccard(canon.decimal_multiset, cand.decimal_multiset)
    if union == 0:
        if canon.raster_sha256 and canon.raster_sha256 == cand.raster_sha256:
            return (True, "exact_raster_no_decimals", Decimal("1"))
        if canon.minhash_sig and cand.minhash_sig and minhash_jaccard(canon.minhash_sig, cand.minhash_sig) == 1.0:
            return (True, "exact_minhash_no_decimals", Decimal("1"))
        return (False, "decimal_verifier_rejected_empty", Decimal("0"))

    if inter == union:
        return (True, "exact_decimal_jaccard_1_00", Decimal("1"))

    if inter * 100 >= union * 98:
        codes_match = bool(canon.code_tokens) and canon.code_tokens == cand.code_tokens
        total_match = (
            canon.declared_total is not None
            and cand.declared_total is not None
            and Decimal(canon.declared_total) == Decimal(cand.declared_total)
        )
        if codes_match and total_match:
            return (True, "guarded_decimal_jaccard_0_98", ratio)
    return (False, "decimal_verifier_rejected", ratio)


def _split_64bit_hex_7(hex_str: str) -> tuple[str, ...]:
    """Split 64-bit hash into 7 disjoint bit chunks (pigeonhole guarantees 1 hit for Hamming <= 6)."""
    val = int(hex_str, 16)
    shifts = (0, 9, 18, 27, 36, 45, 54)
    masks = (0x1FF, 0x1FF, 0x1FF, 0x1FF, 0x1FF, 0x1FF, 0x3FF)
    return tuple(f"{i}:{(val >> s) & m}" for i, (s, m) in enumerate(zip(shifts, masks, strict=False)))


@dataclass(frozen=True)
class RejectedDuplicate:
    candidate_page: int
    canonical_page: int
    candidate_reason: str
    verifier_reason: str
    decimal_jaccard: str


@dataclass(frozen=True)
class DedupResult:
    """Result of 2-stage dedup (`keep` policy: all pages remain stored, duplicates excluded from sums)."""

    kept_pages: tuple[int, ...]
    duplicate_of: dict[int, int]
    excluded_from_summation: frozenset[int]
    links: tuple[GraphLink, ...]
    rejected_candidates: tuple[RejectedDuplicate, ...]
    candidate_checks: int


def _collect_dedup_candidates(
    page: PageStructuralSummary,
    summaries: Sequence[PageStructuralSummary],
    by_raster: dict[str, list[int]],
    by_minhash_band: dict[tuple[int, tuple[int, ...]], list[int]],
    by_phash_chunk: dict[str, list[int]],
    by_dhash_chunk: dict[str, list[int]],
    *,
    n_bands: int,
    band_width: int,
    minhash_threshold: float,
    phash_max: int,
    dhash_max: int,
) -> dict[int, str]:
    cands: dict[int, str] = {}
    if page.raster_sha256:
        for prev_idx in by_raster.get(page.raster_sha256, ()):
            cands.setdefault(prev_idx, "sha256_raster")

    if len(page.minhash_sig) >= n_bands * band_width:
        for b in range(n_bands):
            band = page.minhash_sig[b * band_width : (b + 1) * band_width]
            for prev_idx in by_minhash_band.get((b, band), ()):
                if (
                    prev_idx not in cands
                    and minhash_jaccard(summaries[prev_idx].minhash_sig, page.minhash_sig) >= minhash_threshold
                ):
                    cands[prev_idx] = "minhash_lsh"

    if len(page.phash) == 16 and len(page.dhash) == 16:
        p_hits = {i for ch in _split_64bit_hex_7(page.phash) for i in by_phash_chunk.get(ch, ())}
        d_hits = {i for ch in _split_64bit_hex_7(page.dhash) for i in by_dhash_chunk.get(ch, ())}
        for prev_idx in p_hits & d_hits:
            if prev_idx not in cands:
                prev = summaries[prev_idx]
                if (
                    hamming_hex(prev.phash, page.phash) <= phash_max
                    and hamming_hex(prev.dhash, page.dhash) <= dhash_max
                ):
                    cands[prev_idx] = "perceptual_hash"
    return cands


def _index_canonical_page(
    idx: int,
    page: PageStructuralSummary,
    by_raster: dict[str, list[int]],
    by_minhash_band: dict[tuple[int, tuple[int, ...]], list[int]],
    by_phash_chunk: dict[str, list[int]],
    by_dhash_chunk: dict[str, list[int]],
    *,
    n_bands: int,
    band_width: int,
) -> None:
    if page.raster_sha256:
        by_raster[page.raster_sha256].append(idx)
    if len(page.minhash_sig) >= n_bands * band_width:
        for b in range(n_bands):
            by_minhash_band[(b, page.minhash_sig[b * band_width : (b + 1) * band_width])].append(idx)
    if len(page.phash) == 16 and len(page.dhash) == 16:
        for ch in _split_64bit_hex_7(page.phash):
            by_phash_chunk[ch].append(idx)
        for ch in _split_64bit_hex_7(page.dhash):
            by_dhash_chunk[ch].append(idx)


def deduplicate_pages(
    summaries: Sequence[PageStructuralSummary],
    *,
    snap: str,
    minhash_threshold: float = 0.85,
    phash_max: int = 6,
    dhash_max: int = 6,
) -> DedupResult:
    """Two-stage O(N) page deduplication emitting `duplicate_of` `fs.lib_link` edges."""
    method = _method_digest(minhash_threshold, phash_max, dhash_max)
    by_raster: dict[str, list[int]] = defaultdict(list)
    by_minhash_band: dict[tuple[int, tuple[int, ...]], list[int]] = defaultdict(list)
    by_phash_chunk: dict[str, list[int]] = defaultdict(list)
    by_dhash_chunk: dict[str, list[int]] = defaultdict(list)

    n_bands, band_width = 16, 4
    duplicate_of: dict[int, int] = {}
    links: list[GraphLink] = []
    rejected: list[RejectedDuplicate] = []
    candidate_checks = 0

    for idx, page in enumerate(summaries):
        cands = _collect_dedup_candidates(
            page,
            summaries,
            by_raster,
            by_minhash_band,
            by_phash_chunk,
            by_dhash_chunk,
            n_bands=n_bands,
            band_width=band_width,
            minhash_threshold=minhash_threshold,
            phash_max=phash_max,
            dhash_max=dhash_max,
        )
        matched = False
        for prev_idx in sorted(cands):
            canon = summaries[prev_idx]
            candidate_checks += 1
            ok, verifier_reason, dec_ratio = verify_decimal_duplicate(canon, page)
            if ok:
                duplicate_of[page.page_no] = canon.page_no
                links.append(
                    GraphLink(
                        src=snap,
                        a=page.anchor_ref,
                        dst=snap,
                        b=canon.anchor_ref,
                        relation="duplicate_of",
                        method=method,
                        certainty=float(dec_ratio),
                    )
                )
                matched = True
                break
            rejected.append(
                RejectedDuplicate(
                    candidate_page=page.page_no,
                    canonical_page=canon.page_no,
                    candidate_reason=cands[prev_idx],
                    verifier_reason=verifier_reason,
                    decimal_jaccard=f"{dec_ratio:.4f}",
                )
            )
        if not matched:
            _index_canonical_page(
                idx,
                page,
                by_raster,
                by_minhash_band,
                by_phash_chunk,
                by_dhash_chunk,
                n_bands=n_bands,
                band_width=band_width,
            )

    return DedupResult(
        kept_pages=tuple(p.page_no for p in summaries),
        duplicate_of=duplicate_of,
        excluded_from_summation=frozenset(duplicate_of.keys()),
        links=tuple(links),
        rejected_candidates=tuple(rejected),
        candidate_checks=candidate_checks,
    )
