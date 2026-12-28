"""Streaming O(N) running headers/footers, mutating schema epochs, and 2-pass modifier linking.

Zero regex imports: uses deterministic finite-state tokenization (`tokenize_num_slots`).
"""

from __future__ import annotations

import hashlib
import json
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any

from adapters.ocr.pipeline.incremental import GraphLink
from adapters.ocr.pipeline.summary import PageStructuralSummary

_ROMAN_CHARS = frozenset("ivxlcdm")
_METHOD_HEADERS = hashlib.sha256(b"streaming-headers-epochs/1").hexdigest()
_METHOD_MODIFIERS = hashlib.sha256(b"modifier-footnote-links/1").hexdigest()


def _is_date_token(tok: str) -> bool:
    for sep in (".", "/"):
        if sep in tok:
            parts = tok.split(sep)
            if (
                len(parts) == 3
                and all(p.isascii() and p.isdigit() for p in parts)
                and 1 <= len(parts[0]) <= 2
                and 1 <= len(parts[1]) <= 2
                and len(parts[2]) in (2, 4)
            ):
                return True
    return False


def _is_roman_token(tok: str) -> bool:
    if not tok or len(tok) > 7:
        return False
    low = tok.casefold()
    return all(ch in _ROMAN_CHARS for ch in low) and tok.isupper()


def tokenize_num_slots(text: str) -> str:
    """Regex-free FSM normalizing digits, dates, and Roman numerals into slot tokens."""
    if not text:
        return ""
    tokens = text.strip().split()
    out: list[str] = []
    for raw in tokens:
        lead = ""
        trail = ""
        start = 0
        end = len(raw)
        while start < end and raw[start] in "([{\"'«":
            lead += raw[start]
            start += 1
        while end > start and raw[end - 1] in ")]}\"'».,:;!?":
            trail = raw[end - 1] + trail
            end -= 1
        core = raw[start:end]
        if not core:
            continue
        if _is_date_token(core):
            slot = "<DATE>"
        elif _is_roman_token(core):
            slot = "<ROMAN>"
        else:
            # Scan core character-by-character replacing contiguous digit runs with <NUM>.
            buf: list[str] = []
            in_digits = False
            for ch in core:
                if ch.isascii() and ch.isdigit():
                    if not in_digits:
                        buf.append("<NUM>")
                        in_digits = True
                else:
                    in_digits = False
                    buf.append(ch.casefold())
            slot = "".join(buf)
        if slot == "<NUM>" and out and out[-1] == "<NUM>":
            continue
        out.append(slot)
    return " ".join(out)


def text_similarity(a: str, b: str) -> float:
    """Normalized similarity in [0.0, 1.0] using RapidFuzz when installed, else SequenceMatcher."""
    sa = " ".join(a.casefold().split())
    sb = " ".join(b.casefold().split())
    if not sa and not sb:
        return 1.0
    if not sa or not sb:
        return 0.0
    if sa == sb:
        return 1.0
    try:
        from rapidfuzz import fuzz

        return float(fuzz.ratio(sa, sb)) / 100.0
    except Exception:
        return SequenceMatcher(None, sa, sb).ratio()


def is_column_number_progression(row: Sequence[str]) -> bool:
    """Detect column-numbering header rows such as `1 | 2 | 3 | ... | M` (M >= 3)."""
    nums: list[int] = []
    for cell in row:
        s = cell.strip().strip("().[]")
        if s.isascii() and s.isdigit():
            nums.append(int(s))
    if len(nums) < 3:
        return False
    sequential = sum(1 for a, b in zip(nums, nums[1:], strict=False) if b == a + 1)
    return sequential >= max(2, int(0.6 * (len(nums) - 1))) and nums[0] >= 1


class LinWindowTracker:
    """Sliding window detector (W=8) for short-range repeating margin templates."""

    def __init__(self, window_size: int = 8) -> None:
        self.window_size = max(2, window_size)
        self._window: deque[frozenset[str]] = deque(maxlen=self.window_size)
        self._counts: dict[str, int] = {}

    def observe(self, templates: Sequence[str]) -> set[str]:
        unique = frozenset(t for t in templates if t)
        if len(self._window) == self.window_size:
            evicted = self._window.popleft()
            for t in evicted:
                new_c = self._counts.get(t, 1) - 1
                if new_c <= 0:
                    self._counts.pop(t, None)
                else:
                    self._counts[t] = new_c
        recurring = {t for t in unique if self._counts.get(t, 0) >= 2}
        self._window.append(unique)
        for t in unique:
            self._counts[t] = self._counts.get(t, 0) + 1
        return recurring


class MisraGriesCounter:
    """Bounded-space heavy-hitter streaming counter (Misra-Gries, default k=64)."""

    def __init__(self, k: int = 64) -> None:
        if k < 2:
            raise ValueError("misra_gries_k_must_be_ge_2")
        self.k = k
        self.counters: dict[str, int] = {}
        self.total_observations = 0

    def update(self, item: str) -> None:
        if not item:
            return
        self.total_observations += 1
        if item in self.counters:
            self.counters[item] += 1
        elif len(self.counters) < self.k - 1:
            self.counters[item] = 1
        else:
            drop = [key for key, val in self.counters.items() if val <= 1]
            for key in self.counters:
                self.counters[key] -= 1
            for key in drop:
                self.counters.pop(key, None)

    def frequent(self, min_count: int = 2) -> set[str]:
        return {key for key, val in self.counters.items() if val >= min_count}


@dataclass(frozen=True)
class SchemaMutation:
    page_no: int
    anchor_ref: str
    previous_epoch: int
    new_epoch: int
    reason: str
    similarity: float


@dataclass(frozen=True)
class HeaderAnalysisResult:
    running_headers: frozenset[str]
    running_footers: frozenset[str]
    page_header_templates: dict[int, str]
    page_epochs: dict[int, int]
    mutations: tuple[SchemaMutation, ...]
    links: tuple[GraphLink, ...]


def _flatten_header(rows: Sequence[Sequence[str]]) -> str:
    return " | ".join(" ".join(c.strip() for c in r if c.strip()) for r in rows if any(c.strip() for c in r))


def _collect_running_templates(
    summaries: Sequence[PageStructuralSummary],
    *,
    window_size: int,
    misra_k: int,
) -> tuple[frozenset[str], frozenset[str], dict[int, str]]:
    top_win, bot_win = LinWindowTracker(window_size), LinWindowTracker(window_size)
    top_mg, bot_mg = MisraGriesCounter(misra_k), MisraGriesCounter(misra_k)
    running_headers: set[str] = set()
    running_footers: set[str] = set()
    page_header_templates: dict[int, str] = {}
    for s in summaries:
        t_slots = [tokenize_num_slots(ln) for ln in s.top_lines if ln.strip()]
        b_slots = [tokenize_num_slots(ln) for ln in s.bottom_lines if ln.strip()]
        running_headers.update(top_win.observe(t_slots))
        running_footers.update(bot_win.observe(b_slots))
        for sl in t_slots:
            top_mg.update(sl)
        for sl in b_slots:
            bot_mg.update(sl)
        if t_slots:
            page_header_templates[s.page_no] = t_slots[0]
    min_mg_count = max(3, len(summaries) // 20) if len(summaries) >= 20 else 3
    running_headers.update(top_mg.frequent(min_mg_count))
    running_footers.update(bot_mg.frequent(min_mg_count))
    return frozenset(running_headers), frozenset(running_footers), page_header_templates


def _track_header_epochs(
    summaries: Sequence[PageStructuralSummary],
    *,
    snap: str,
    header_sim_threshold: float,
) -> tuple[dict[int, int], tuple[SchemaMutation, ...], tuple[GraphLink, ...]]:
    epoch = 0
    active_hdr_text = ""
    active_hdr_anchor: str | None = None
    active_col_types: tuple[str, ...] = ()
    page_epochs: dict[int, int] = {}
    mutations: list[SchemaMutation] = []
    links: list[GraphLink] = []

    for s in summaries:
        if not s.table_header_rows:
            page_epochs[s.page_no] = epoch
            continue
        hdr_text = _flatten_header(s.table_header_rows)
        has_num_prog = any(is_column_number_progression(r) for r in s.table_header_rows)
        if not active_hdr_text:
            active_hdr_text, active_hdr_anchor, active_col_types = hdr_text, s.anchor_ref, s.table_col_types
            page_epochs[s.page_no] = epoch
            continue
        sim = text_similarity(active_hdr_text, hdr_text)
        col_count_same = (
            not active_col_types or not s.table_col_types or len(active_col_types) == len(s.table_col_types)
        )
        if sim >= header_sim_threshold or (has_num_prog and col_count_same):
            if active_hdr_anchor is not None and active_hdr_anchor != s.anchor_ref:
                links.append(
                    GraphLink(
                        src=snap,
                        a=s.anchor_ref,
                        dst=snap,
                        b=active_hdr_anchor,
                        relation="repeats_header_of",
                        method=_METHOD_HEADERS,
                        certainty=max(sim, 0.85 if has_num_prog else sim),
                    )
                )
        else:
            prev_epoch = epoch
            epoch += 1
            mutations.append(
                SchemaMutation(
                    page_no=s.page_no,
                    anchor_ref=s.anchor_ref,
                    previous_epoch=prev_epoch,
                    new_epoch=epoch,
                    reason="header_column_shift" if not col_count_same else "header_text_mutation",
                    similarity=round(sim, 4),
                )
            )
            if active_hdr_anchor is not None and active_hdr_anchor != s.anchor_ref:
                links.append(
                    GraphLink(
                        src=snap,
                        a=s.anchor_ref,
                        dst=snap,
                        b=active_hdr_anchor,
                        relation="schema_mutation_at",
                        method=_METHOD_HEADERS,
                        certainty=round(1.0 - sim, 6),
                    )
                )
            active_hdr_text, active_hdr_anchor, active_col_types = hdr_text, s.anchor_ref, s.table_col_types
        page_epochs[s.page_no] = epoch
    return page_epochs, tuple(mutations), tuple(links)


def analyze_headers_and_epochs(
    summaries: Sequence[PageStructuralSummary],
    *,
    snap: str,
    window_size: int = 8,
    misra_k: int = 64,
    header_sim_threshold: float = 0.85,
) -> HeaderAnalysisResult:
    """Two-step O(N) streaming detection of running headers/footers, repeats, and schema_epoch shifts."""
    running_headers, running_footers, page_header_templates = _collect_running_templates(
        summaries, window_size=window_size, misra_k=misra_k
    )
    page_epochs, mutations, links = _track_header_epochs(
        summaries, snap=snap, header_sim_threshold=header_sim_threshold
    )
    return HeaderAnalysisResult(
        running_headers=running_headers,
        running_footers=running_footers,
        page_header_templates=page_header_templates,
        page_epochs=page_epochs,
        mutations=mutations,
        links=links,
    )


def _extract_leading_footnote_marker(line: str) -> str | None:
    """Regex-free FSM extracting leading footnote markers: `*`, `†`, `‡`, `(N)`, `[N]`."""
    s = line.strip()
    if not s:
        return None
    if s[0] in ("*", "†", "‡"):
        end = 0
        while end < len(s) and s[end] in ("*", "†", "‡"):
            end += 1
        return s[:end]
    if s[0] in ("(", "["):
        closer = ")" if s[0] == "(" else "]"
        pos = s.find(closer)
        if 2 <= pos <= 5 and s[1:pos].isascii() and s[1:pos].isdigit():
            return s[: pos + 1]
    return None


@dataclass(frozen=True)
class ModifierLinkResult:
    links: tuple[GraphLink, ...]
    footnotes: dict[str, tuple[str, str]]  # marker -> (anchor_ref, text)
    modifiers: dict[str, str]  # modifier_name -> source_anchor_ref


def link_global_modifiers_and_footnotes(
    pages: Sequence[Mapping[str, Any]],
    *,
    snap: str,
    modifier_matchers: Sequence[tuple[str, Callable[[str], bool]]] = (),
) -> ModifierLinkResult:
    """Two-pass immutable linking of global modifiers and footnotes without mutating raw cells."""
    footnotes: dict[str, tuple[str, str]] = {}
    modifiers: dict[str, str] = {}

    # Pass 1: tail-to-head discovery.
    for page in reversed(pages):
        pno = int(page.get("page_no", page.get("page", 1)))
        anchor = str(page.get("anchor_ref") or f"p{pno}-head")
        text = str(page.get("text") or "")
        for line in reversed(text.splitlines()):
            stripped = line.strip()
            if not stripped:
                continue
            marker = _extract_leading_footnote_marker(stripped)
            if marker is not None and marker not in footnotes:
                footnotes[marker] = (anchor, stripped)
            for mod_name, predicate in modifier_matchers:
                if mod_name not in modifiers and predicate(stripped):
                    modifiers[mod_name] = anchor

    # Pass 2: head-to-tail immutable graph links.
    links: list[GraphLink] = []
    seen_edges: set[tuple[str, str, str]] = set()
    for page in pages:
        pno = int(page.get("page_no", page.get("page", 1)))
        anchor = str(page.get("anchor_ref") or f"p{pno}-head")
        text = str(page.get("text") or "")
        for mod_name, src_anchor in modifiers.items():
            if src_anchor != anchor:
                key = (src_anchor, anchor, "modifies_scope")
                if key not in seen_edges:
                    seen_edges.add(key)
                    links.append(
                        GraphLink(
                            src=snap,
                            a=src_anchor,
                            dst=snap,
                            b=anchor,
                            relation="modifies_scope",
                            method=hashlib.sha256(
                                json.dumps({"m": _METHOD_MODIFIERS, "k": mod_name}, sort_keys=True).encode("utf-8")
                            ).hexdigest(),
                            certainty=1.0,
                        )
                    )
        for marker, (fn_anchor, _) in footnotes.items():
            if fn_anchor != anchor and marker in text:
                key = (anchor, fn_anchor, "footnote_ref_of")
                if key not in seen_edges:
                    seen_edges.add(key)
                    links.append(
                        GraphLink(
                            src=snap,
                            a=anchor,
                            dst=snap,
                            b=fn_anchor,
                            relation="footnote_ref_of",
                            method=_METHOD_MODIFIERS,
                            certainty=0.95,
                        )
                    )

    return ModifierLinkResult(links=tuple(links), footnotes=footnotes, modifiers=modifiers)
