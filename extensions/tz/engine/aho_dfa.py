"""Aho-Corasick multi-pattern matcher and table-driven Unicode general-category DFA (zero regexes)."""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any
import unicodedata


@dataclass(frozen=True)
class TokenSpan:
    kind: str
    text: str
    start: int
    end: int


class AhoCorasickMatcher:
    """Uses `daachorse` or `pyahocorasick` when installed; else pure-Python O(n+m) automaton."""

    def __init__(self, patterns: Sequence[str], *, casefold: bool = True) -> None:
        self.casefold = casefold
        cleaned = sorted({(p.casefold() if casefold else p) for p in patterns if p})
        self.patterns = tuple(cleaned)
        self._backend_name = "pure_python_aho_corasick"
        self._daachorse: Any | None = None
        self._pyaho: Any | None = None
        self._next: list[dict[str, int]] = [{}]
        self._fail: list[int] = [0]
        self._out: list[list[str]] = [[]]

        if not self.patterns:
            return
        try:
            import daachorse  # type: ignore[import-not-found]

            self._daachorse = daachorse.DoubleArrayAhoCorasick(self.patterns)
            self._backend_name = "daachorse"
            return
        except Exception:
            pass
        try:
            import ahocorasick  # type: ignore[import-not-found]

            auto = ahocorasick.Automaton()
            for idx, pat in enumerate(self.patterns):
                auto.add_word(pat, (idx, pat))
            auto.make_automaton()
            self._pyaho = auto
            self._backend_name = "pyahocorasick"
            return
        except Exception:
            pass
        self._build_trie()

    @property
    def backend(self) -> str:
        return self._backend_name

    def _build_trie(self) -> None:
        for pat in self.patterns:
            state = 0
            for ch in pat:
                nxt = self._next[state].get(ch)
                if nxt is None:
                    nxt = len(self._next)
                    self._next[state][ch] = nxt
                    self._next.append({})
                    self._fail.append(0)
                    self._out.append([])
                state = nxt
            self._out[state].append(pat)

        q: deque[int] = deque()
        for ch, nxt in self._next[0].items():
            self._fail[nxt] = 0
            q.append(nxt)
        while q:
            cur = q.popleft()
            for ch, nxt in self._next[cur].items():
                q.append(nxt)
                f = self._fail[cur]
                while f != 0 and ch not in self._next[f]:
                    f = self._fail[f]
                self._fail[nxt] = self._next[f].get(ch, 0)
                self._out[nxt].extend(self._out[self._fail[nxt]])

    def find_all(self, text: str) -> list[TokenSpan]:
        if not text or not self.patterns:
            return []
        hay = text.casefold() if self.casefold else text
        spans: list[TokenSpan] = []
        if self._daachorse is not None:
            for m in self._daachorse.find_overlapping(hay):
                s, e = m.start(), m.end()
                spans.append(TokenSpan("lexicon", text[s:e], s, e))
            return spans
        if self._pyaho is not None:
            for end_idx, (_id, pat) in self._pyaho.iter(hay):
                s = end_idx - len(pat) + 1
                e = end_idx + 1
                spans.append(TokenSpan("lexicon", text[s:e], s, e))
            return spans
        state = 0
        for idx, ch in enumerate(hay):
            while state != 0 and ch not in self._next[state]:
                state = self._fail[state]
            state = self._next[state].get(ch, 0)
            if self._out[state]:
                for pat in self._out[state]:
                    s = idx - len(pat) + 1
                    e = idx + 1
                    spans.append(TokenSpan("lexicon", text[s:e], s, e))
        return spans


class UnicodeTableDfa:
    """Table-driven DFA scanning spans strictly via `unicodedata.category()`."""

    def __init__(self, fsm_config: Mapping[str, Any]) -> None:
        self._cat_to_group: dict[str, str] = {}
        for grp, cats in (fsm_config.get("category_groups") or {}).items():
            for cat in cats:
                self._cat_to_group[str(cat)] = str(grp)
        self._transitions: dict[str, dict[str, str]] = {
            str(st): {str(k): str(v) for k, v in table.items()}
            for st, table in (fsm_config.get("transitions") or {}).items()
        }
        self._accept: dict[str, str] = {
            str(st): str(kind) for st, kind in (fsm_config.get("accept_states") or {}).items()
        }
        self._lit_seps: frozenset[str] = frozenset(fsm_config.get("literal_separators") or ())

    @classmethod
    def from_json_file(cls, path: Path | str) -> "UnicodeTableDfa":
        return cls(json.loads(Path(path).read_text(encoding="utf-8")))

    def _group(self, ch: str) -> str:
        cat = unicodedata.category(ch)
        grp = self._cat_to_group.get(cat, "OTHER")
        if grp == "P" and ch not in self._lit_seps:
            return "OTHER"
        return grp

    def scan(self, text: str) -> list[TokenSpan]:
        if not text:
            return []
        spans: list[TokenSpan] = []
        state = "START"
        tok_start = -1
        last_accept: tuple[int, str] | None = None
        i = 0
        n = len(text)
        while i < n:
            grp = self._group(text[i])
            nxt = self._transitions.get(state, {}).get(grp)
            if nxt is not None:
                if state == "START":
                    tok_start = i
                state = nxt
                if state in self._accept:
                    last_accept = (i + 1, self._accept[state])
                i += 1
                continue
            if last_accept is not None and tok_start >= 0:
                end_pos, kind = last_accept
                spans.append(TokenSpan(kind, text[tok_start:end_pos], tok_start, end_pos))
                i = end_pos
            elif state != "START" and tok_start >= 0:
                i = tok_start + 1
            else:
                i += 1
            state = "START"
            tok_start = -1
            last_accept = None
        if last_accept is not None and tok_start >= 0:
            end_pos, kind = last_accept
            spans.append(TokenSpan(kind, text[tok_start:end_pos], tok_start, end_pos))
        return spans
