"""Backward-compatible re-exports of zero-regex Aho-Corasick and Unicode-DFA lexers."""

from __future__ import annotations

from adapters.extensions.lexers import AhoCorasickMatcher, TokenSpan, UnicodeTableDfa

__all__ = ["AhoCorasickMatcher", "TokenSpan", "UnicodeTableDfa"]
