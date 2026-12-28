"""Domain-neutral zero-regex lexers: Aho-Corasick, Unicode-category DFA, and tokenizers."""

from __future__ import annotations

import json
import logging
import unicodedata
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_logger = logging.getLogger(__name__)
DEFAULT_EXTRA_WORD_CHARS: frozenset[str] = frozenset({"%", "№"})


def norm_text(text: str) -> str:
    """Canonical zero-regex normalization: collapse whitespace, casefold, fold yo->e."""
    return " ".join((text or "").split()).casefold().replace("ё", "е")


def tokenize_unigrams_bigrams(
    text: str,
    *,
    extra_word_chars: frozenset[str] = DEFAULT_EXTRA_WORD_CHARS,
) -> tuple[str, ...]:
    """Character-based tokenizer producing normalized unigrams and adjacent bigrams."""
    normalized = (text or "").casefold().replace("ё", "е")
    words: list[str] = []
    buf: list[str] = []
    for ch in normalized:
        if ch.isalnum() or ch in extra_word_chars:
            buf.append(ch)
        elif buf:
            words.append("".join(buf))
            buf.clear()
    if buf:
        words.append("".join(buf))
    tokens = list(words)
    for idx in range(len(words) - 1):
        tokens.append(f"{words[idx]}_{words[idx + 1]}")
    return tuple(tokens)


@dataclass(frozen=True)
class TokenSpan:
    """Exact character span matched by a lexer or DFA."""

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
        if self._try_init_native():
            return
        self._build_trie()

    def _try_init_native(self) -> bool:
        try:
            import daachorse

            self._daachorse = daachorse.DoubleArrayAhoCorasick(self.patterns)
            self._backend_name = "daachorse"
            return True
        except Exception as exc:
            _logger.debug("daachorse backend unavailable: %s", exc)
        try:
            import ahocorasick

            auto = ahocorasick.Automaton()
            for idx, pat in enumerate(self.patterns):
                auto.add_word(pat, (idx, pat))
            auto.make_automaton()
            self._pyaho = auto
            self._backend_name = "pyahocorasick"
            return True
        except Exception as exc:
            _logger.debug("pyahocorasick backend unavailable: %s", exc)
            return False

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

        queue: deque[int] = deque()
        for nxt in self._next[0].values():
            self._fail[nxt] = 0
            queue.append(nxt)
        while queue:
            cur = queue.popleft()
            for ch, nxt in self._next[cur].items():
                queue.append(nxt)
                fail_state = self._fail[cur]
                while fail_state != 0 and ch not in self._next[fail_state]:
                    fail_state = self._fail[fail_state]
                self._fail[nxt] = self._next[fail_state].get(ch, 0)
                self._out[nxt].extend(self._out[self._fail[nxt]])

    def find_all(self, text: str) -> list[TokenSpan]:
        if not text or not self.patterns:
            return []
        hay = text.casefold() if self.casefold else text
        if self._daachorse is not None:
            return [
                TokenSpan("lexicon", text[m.start() : m.end()], m.start(), m.end())
                for m in self._daachorse.find_overlapping(hay)
            ]
        if self._pyaho is not None:
            return [
                TokenSpan("lexicon", text[end_idx - len(pat) + 1 : end_idx + 1], end_idx - len(pat) + 1, end_idx + 1)
                for end_idx, (_id, pat) in self._pyaho.iter(hay)
            ]
        return self._scan_pure_python(text, hay)

    def _scan_pure_python(self, text: str, hay: str) -> list[TokenSpan]:
        spans: list[TokenSpan] = []
        state = 0
        for idx, ch in enumerate(hay):
            while state != 0 and ch not in self._next[state]:
                state = self._fail[state]
            state = self._next[state].get(ch, 0)
            if self._out[state]:
                for pat in self._out[state]:
                    start = idx - len(pat) + 1
                    end = idx + 1
                    spans.append(TokenSpan("lexicon", text[start:end], start, end))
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
    def from_json_file(cls, path: Path | str) -> UnicodeTableDfa:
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
        idx = 0
        length = len(text)
        while idx < length:
            grp = self._group(text[idx])
            nxt = self._transitions.get(state, {}).get(grp)
            if nxt is not None:
                if state == "START":
                    tok_start = idx
                state = nxt
                if state in self._accept:
                    last_accept = (idx + 1, self._accept[state])
                idx += 1
                continue
            if last_accept is not None and tok_start >= 0:
                end_pos, kind = last_accept
                spans.append(TokenSpan(kind, text[tok_start:end_pos], tok_start, end_pos))
                idx = end_pos
            elif state != "START" and tok_start >= 0:
                idx = tok_start + 1
            else:
                idx += 1
            state = "START"
            tok_start = -1
            last_accept = None
        if last_accept is not None and tok_start >= 0:
            end_pos, kind = last_accept
            spans.append(TokenSpan(kind, text[tok_start:end_pos], tok_start, end_pos))
        return spans
