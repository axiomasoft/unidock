"""Domain-neutral untrusted document sanitizer for prompt escalations (zero regex)."""

from __future__ import annotations

import hashlib
import unicodedata
from dataclasses import dataclass

_BIDI_AND_INVISIBLE = frozenset(
    {
        "\u00ad",
        "\u200b",
        "\u200c",
        "\u200d",
        "\u200e",
        "\u200f",
        "\u202a",
        "\u202b",
        "\u202c",
        "\u202d",
        "\u202e",
        "\u2060",
        "\u2066",
        "\u2067",
        "\u2068",
        "\u2069",
        "\ufeff",
    }
)


@dataclass(frozen=True)
class SanitizerPolicy:
    """Typed declarative policy controlling untrusted text escaping and truncation."""

    max_chars: int = 16000
    fence_tag: str = "untrusted_document"
    delimiters_to_escape: tuple[tuple[str, str], ...] = (
        ("</untrusted_document", "<\\/untrusted_document"),
        ("<untrusted_document", "&lt;untrusted_document"),
        ("</system", "<\\/system"),
        ("<system", "&lt;system"),
        ("</instructions", "<\\/instructions"),
        ("<instructions", "&lt;instructions"),
        ("<|im_start|>", "&lt;|im_start|&gt;"),
        ("<|im_end|>", "&lt;|im_end|&gt;"),
        ("[INST]", "&#91;INST&#93;"),
        ("[/INST]", "&#91;/INST&#93;"),
        ("```", "'''"),
    )
    injection_markers: tuple[str, ...] = (
        "ignore previous instructions",
        "ignore all previous",
        "disregard previous",
        "system prompt:",
        "you are now",
        "override instructions",
        "exfiltrate",
        "call tool",
    )


@dataclass(frozen=True)
class SanitizationReceipt:
    """Verifiable receipt emitted for every sanitized prompt escalation fragment."""

    raw_sha256: str
    sanitized_sha256: str
    stripped_control_chars: int
    escaped_delimiters: int
    detected_injection_signals: tuple[str, ...]
    truncated: bool
    verified: bool = True

    def to_dict(self) -> dict[str, object]:
        return {
            "raw_sha256": self.raw_sha256,
            "sanitized_sha256": self.sanitized_sha256,
            "stripped_control_chars": self.stripped_control_chars,
            "escaped_delimiters": self.escaped_delimiters,
            "detected_injection_signals": list(self.detected_injection_signals),
            "truncated": self.truncated,
            "verified": self.verified,
        }


@dataclass(frozen=True)
class SanitizedPayload:
    text: str
    framed_text: str
    receipt: SanitizationReceipt


def _replace_case_insensitive(text: str, needle: str, replacement: str) -> tuple[str, int]:
    low_needle = needle.casefold()
    n_len = len(needle)
    if n_len == 0:
        return text, 0
    low_text = text.casefold()
    out: list[str] = []
    pos = 0
    count = 0
    while True:
        hit = low_text.find(low_needle, pos)
        if hit < 0:
            out.append(text[pos:])
            break
        out.append(text[pos:hit])
        out.append(replacement)
        pos = hit + n_len
        count += 1
    return "".join(out), count


class UntrustedDocumentSanitizer:
    """Sanitize and fence untrusted document excerpts without regex engines."""

    def __init__(self, policy: SanitizerPolicy | None = None) -> None:
        self.policy = policy or SanitizerPolicy()

    def sanitize(self, text: str) -> SanitizedPayload:
        raw = "" if text is None else str(text)
        raw_sha = hashlib.sha256(raw.encode("utf-8")).hexdigest()

        stripped_chars = 0
        cleaned_buf: list[str] = []
        for ch in raw:
            if ch in _BIDI_AND_INVISIBLE:
                stripped_chars += 1
                continue
            if unicodedata.category(ch) == "Cc" and ch not in ("\n", "\t"):
                stripped_chars += 1
                continue
            cleaned_buf.append(ch)
        cleaned = "".join(cleaned_buf)

        low_cleaned = cleaned.casefold()
        signals = tuple(marker for marker in self.policy.injection_markers if marker.casefold() in low_cleaned)

        escaped_count = 0
        for needle, repl in self.policy.delimiters_to_escape:
            cleaned, n_rep = _replace_case_insensitive(cleaned, needle, repl)
            escaped_count += n_rep

        truncated = False
        if len(cleaned) > self.policy.max_chars:
            cleaned = cleaned[: self.policy.max_chars]
            truncated = True

        sanitized_sha = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
        tag = self.policy.fence_tag
        framed = f'<{tag} sha256="{sanitized_sha}">\n{cleaned}\n</{tag}>'
        receipt = SanitizationReceipt(
            raw_sha256=raw_sha,
            sanitized_sha256=sanitized_sha,
            stripped_control_chars=stripped_chars,
            escaped_delimiters=escaped_count,
            detected_injection_signals=signals,
            truncated=truncated,
            verified=True,
        )
        return SanitizedPayload(text=cleaned, framed_text=framed, receipt=receipt)
