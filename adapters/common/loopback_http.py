"""Hardened loopback-only HTTP JSON client and shared VLM output guards (SSRF-safe)."""

from __future__ import annotations

import json
import urllib.request
from collections import Counter
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlparse

LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "::1", "localhost"})


def is_forbidden_thinking_model(model_name: str) -> bool:
    """Return True if `model_name` denotes a forbidden reasoning/thinking variant."""
    low = (model_name or "").strip().lower()
    return "thinking" in low


def detect_ngram_repetition(text: str, *, n: int = 4, max_repeats: int = 3) -> bool:
    """Detect degenerate n-gram repetition loops in VLM text output."""
    if not text or n <= 0 or max_repeats <= 0:
        return False
    tokens = text.split()
    if len(tokens) >= n * max_repeats:
        grams = [tuple(tokens[i : i + n]) for i in range(len(tokens) - n + 1)]
        if grams and Counter(grams).most_common(1)[0][1] >= max_repeats:
            return True
    char_n = max(4, n * 2)
    if len(text) >= char_n * max_repeats:
        cgrams = [text[i : i + char_n] for i in range(len(text) - char_n + 1)]
        if cgrams and Counter(cgrams).most_common(1)[0][1] >= max_repeats * 2:
            return True
    return False


def validate_loopback_url(endpoint: str | None) -> str:
    """Validate that `endpoint` is a plain http:// loopback URL without credentials or fragments."""
    if not isinstance(endpoint, str) or not endpoint.strip():
        raise ValueError("unsafe_or_missing_endpoint")
    parsed = urlparse(endpoint)
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("unsafe_or_missing_endpoint") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("unsafe_or_missing_endpoint")
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "http" or host not in LOOPBACK_HOSTS or parsed.username or parsed.password or parsed.fragment:
        raise ValueError("unsafe_or_missing_endpoint")
    return endpoint


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Fail-closed redirect handler rejecting all 3xx responses to prevent SSRF pivots."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        raise ValueError("loopback_redirect_forbidden")


class LoopbackHttpClient:
    """Hardened single-attempt loopback HTTP JSON client (no proxies, no redirects, bounded reads)."""

    max_retries: int = 0

    def __init__(
        self,
        endpoint: str,
        *,
        timeout_s: float = 30.0,
        max_response_bytes: int = 1 << 20,
    ) -> None:
        self.endpoint = validate_loopback_url(endpoint)
        if timeout_s <= 0 or timeout_s > 600:
            raise ValueError("invalid_timeout_s")
        if max_response_bytes <= 0:
            raise ValueError("invalid_max_response_bytes")
        self.timeout_s = float(timeout_s)
        self.max_response_bytes = int(max_response_bytes)
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def post_json(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """POST a JSON object to the validated loopback endpoint and return the parsed JSON object."""
        raw_body = json.dumps(dict(payload), ensure_ascii=False).encode("utf-8")
        validate_loopback_url(self.endpoint)
        req = urllib.request.Request(  # noqa: S310 - scheme validated as http loopback
            self.endpoint,
            data=raw_body,
            headers={"Content-Type": "application/json", "Accept-Encoding": "identity"},
            method="POST",
        )
        with self._opener.open(req, timeout=self.timeout_s) as resp:
            enc = (resp.headers.get("Content-Encoding") or "identity").strip().lower()
            if enc != "identity":
                raise ValueError("unexpected_content_encoding")
            data = resp.read(self.max_response_bytes + 1)
        if len(data) > self.max_response_bytes:
            raise ValueError("response_too_large")
        parsed = json.loads(data.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("invalid_json_object")
        return parsed


__all__ = [
    "LOOPBACK_HOSTS",
    "LoopbackHttpClient",
    "detect_ngram_repetition",
    "is_forbidden_thinking_model",
    "validate_loopback_url",
]
