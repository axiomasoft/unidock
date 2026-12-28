"""Shared safe XML/text decoding, homoglyph policy, Decimal 4-state helpers, and address/1 (zero regex)."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext
from typing import Any


@dataclass(frozen=True)
class HomoglyphPolicy:
    """Typed declarative Cyrillic-to-Latin confusable mapping for XML tag names."""

    policy_id: str
    replacements: Mapping[str, str]
    verified: bool = True

    def translate_tag(self, tag: str) -> tuple[str, bool]:
        changed = False
        out_chars: list[str] = []
        for ch in tag:
            rep = self.replacements.get(ch)
            if rep is not None:
                out_chars.append(rep)
                changed = True
            else:
                out_chars.append(ch)
        return "".join(out_chars), changed


DEFAULT_CYRILLIC_HOMOGLYPH_POLICY = HomoglyphPolicy(
    policy_id="cyrillic_xml_tag_confusables_v1",
    replacements={
        "А": "A",
        "В": "B",
        "Е": "E",
        "К": "K",
        "М": "M",
        "Н": "H",
        "О": "O",
        "Р": "P",
        "С": "C",
        "Т": "T",
        "У": "Y",
        "Х": "X",
        "а": "a",
        "е": "e",
        "о": "o",
        "р": "p",
        "с": "c",
        "х": "x",
        "у": "y",
        "І": "I",
        "і": "i",
        "Ј": "J",
        "ј": "j",
        "Ѕ": "S",
        "ѕ": "s",
    },
    verified=True,
)


def _is_tag_name_char(ch: str) -> bool:
    return ch.isalnum() or ch in ("_", "-", ":", ".")


def normalize_xml_tag_homoglyphs(
    text: str,
    policy: HomoglyphPolicy = DEFAULT_CYRILLIC_HOMOGLYPH_POLICY,
) -> tuple[str, tuple[dict[str, str], ...]]:
    """Normalize Cyrillic confusables ONLY inside XML element tag names, never in text/attrs."""
    out: list[str] = []
    repaired: list[dict[str, str]] = []
    n = len(text)
    i = 0
    while i < n:
        if text[i] != "<":
            out.append(text[i])
            i += 1
            continue
        if text.startswith("<!--", i):
            end = text.find("-->", i + 4)
            chunk_end = n if end < 0 else end + 3
            out.append(text[i:chunk_end])
            i = chunk_end
            continue
        if text.startswith("<![CDATA[", i):
            end = text.find("]]>", i + 9)
            chunk_end = n if end < 0 else end + 3
            out.append(text[i:chunk_end])
            i = chunk_end
            continue
        if text.startswith("<?", i) or text.startswith("<!", i):
            end = text.find(">", i + 2)
            chunk_end = n if end < 0 else end + 1
            out.append(text[i:chunk_end])
            i = chunk_end
            continue
        out.append("<")
        i += 1
        if i < n and text[i] == "/":
            out.append("/")
            i += 1
        name_start = i
        while i < n and _is_tag_name_char(text[i]):
            i += 1
        raw_name = text[name_start:i]
        fixed_name, changed = policy.translate_tag(raw_name)
        out.append(fixed_name)
        if changed:
            repaired.append({"from": raw_name, "to": fixed_name, "policy_id": policy.policy_id})
    return "".join(out), tuple(repaired)


def _strip_xml_encoding_decl(text: str) -> str:
    """Strip explicit XML encoding attribute so ElementTree parses decoded Unicode cleanly."""
    stripped = text.lstrip()
    if not stripped.startswith("<?xml"):
        return text
    decl_end = text.find("?>")
    if decl_end < 0:
        return text
    decl = text[: decl_end + 2]
    low = decl.lower()
    idx = low.find("encoding")
    if idx < 0:
        return text
    eq = decl.find("=", idx + 8)
    if eq < 0 or eq > decl_end:
        return text
    q_idx = eq + 1
    while q_idx < decl_end and decl[q_idx].isspace():
        q_idx += 1
    if q_idx >= decl_end or decl[q_idx] not in ('"', "'"):
        return text
    quote = decl[q_idx]
    q_end = decl.find(quote, q_idx + 1)
    if q_end < 0 or q_end > decl_end:
        return text
    new_decl = decl[:idx] + decl[q_end + 1 :]
    return new_decl + text[decl_end + 2 :]


def _detect_bomless_utf16(data: bytes) -> str | None:
    sample = data[:128]
    if len(sample) < 4:
        return None
    if sample.startswith(b"<\x00") or sample.startswith(b"\x00\x00"):
        odd_nuls = sum(1 for i in range(1, len(sample), 2) if sample[i] == 0)
        even_nuls = sum(1 for i in range(0, len(sample), 2) if sample[i] == 0)
        if odd_nuls > even_nuls and odd_nuls >= len(sample) // 4:
            return "utf-16-le"
    if sample.startswith(b"\x00<"):
        even_nuls = sum(1 for i in range(0, len(sample), 2) if sample[i] == 0)
        odd_nuls = sum(1 for i in range(1, len(sample), 2) if sample[i] == 0)
        if even_nuls > odd_nuls and even_nuls >= len(sample) // 4:
            return "utf-16-be"
    return None


def decode_legacy_text(raw: bytes | bytearray, *, preferred: str | None = None) -> tuple[str, str]:
    """Decode UTF-8, UTF-16LE/BE (with or without BOM), Windows-1251, or CP866 without regex."""
    data = bytes(raw)
    if data.startswith(b"\xef\xbb\xbf"):
        return data[3:].decode("utf-8"), "utf-8"
    if data.startswith(b"\xff\xfe"):
        return data[2:].decode("utf-16-le"), "utf-16-le"
    if data.startswith(b"\xfe\xff"):
        return data[2:].decode("utf-16-be"), "utf-16-be"
    bomless_u16 = _detect_bomless_utf16(data)
    if bomless_u16 is not None:
        return data.decode(bomless_u16), bomless_u16
    if preferred:
        return data.decode(preferred), preferred
    head = data[:256].lower()
    if b"windows-1251" in head or b"cp1251" in head:
        return data.decode("windows-1251"), "windows-1251"
    if b"utf-16le" in head:
        return data.decode("utf-16-le"), "utf-16-le"
    if b"utf-16be" in head:
        return data.decode("utf-16-be"), "utf-16-be"
    if b"cp866" in head or b"ibm866" in head:
        return data.decode("cp866"), "cp866"
    try:
        return data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        pass
    cp1251 = data.decode("windows-1251")
    cp866 = data.decode("cp866")
    box_866 = sum(1 for ch in cp866 if "\u2500" <= ch <= "\u259f")
    box_1251 = sum(1 for ch in cp1251 if "\u2500" <= ch <= "\u259f")
    cyr_1251 = sum(1 for ch in cp1251 if "\u0400" <= ch <= "\u04ff")
    cyr_866 = sum(1 for ch in cp866 if "\u0400" <= ch <= "\u04ff")
    if box_866 > box_1251 or (box_866 == box_1251 and cyr_1251 >= cyr_866):
        return cp1251, "windows-1251"
    return cp866, "cp866"


def safe_parse_xml(raw: bytes | str) -> ET.Element:
    """Parse XML strictly rejecting DTD/ENTITY declarations."""
    text = decode_legacy_text(raw)[0] if isinstance(raw, (bytes, bytearray)) else raw
    upper = text.upper()
    if "<!DOCTYPE" in upper or "<!ENTITY" in upper:
        raise ValueError("xml_dtd_forbidden")
    return ET.fromstring(_strip_xml_encoding_decl(text))  # noqa: S314 - DTD/ENTITY rejected above


def safe_parse_xml_with_audit(
    raw: bytes | str,
    *,
    normalize_homoglyphs: bool = True,
    homoglyph_policy: HomoglyphPolicy = DEFAULT_CYRILLIC_HOMOGLYPH_POLICY,
) -> tuple[ET.Element, str, tuple[dict[str, str], ...]]:
    """Decode, optionally normalize Cyrillic XML tag homoglyphs, reject DTD/ENTITY, and parse."""
    if isinstance(raw, (bytes, bytearray)):
        text, encoding = decode_legacy_text(raw)
    else:
        text, encoding = raw, "utf-8"
    upper = text.upper()
    if "<!DOCTYPE" in upper or "<!ENTITY" in upper:
        raise ValueError("xml_dtd_forbidden")
    repaired: tuple[dict[str, str], ...] = ()
    if normalize_homoglyphs:
        text, repaired = normalize_xml_tag_homoglyphs(text, homoglyph_policy)
    return ET.fromstring(_strip_xml_encoding_decl(text)), encoding, repaired  # noqa: S314 - DTD/ENTITY rejected above


def local_tag(tag: str) -> str:
    """Strip XML Clark-notation namespace `{uri}Local` -> `Local`."""
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    return tag


@dataclass(frozen=True)
class FourStateDecimal:
    """Strict 4-state numeric value (`zero`, `empty_string`, `absent`, `gap`, `present`)."""

    state: str
    value: Decimal | None = None
    raw: str | None = None
    gap_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"state": self.state}
        if self.value is not None:
            out["value"] = format(self.value, "f")
        if self.raw is not None:
            out["raw"] = self.raw
        if self.gap_reason is not None:
            out["gap_reason"] = self.gap_reason
        return out


def parse_four_state_decimal(raw: str | None) -> FourStateDecimal:
    """Parse an exact Decimal while keeping `0`, `""`, `absent`, and `gap` distinct."""
    if raw is None:
        return FourStateDecimal(state="absent")
    stripped = raw.replace("\u00a0", " ").replace("\u202f", " ").strip()
    if stripped == "":
        return FourStateDecimal(state="empty_string", raw=raw)
    cleaned = stripped.replace(" ", "").replace(",", ".")
    try:
        with localcontext() as ctx:
            ctx.prec = 256
            ctx.rounding = ROUND_HALF_UP
            val = Decimal(cleaned)
    except InvalidOperation:
        return FourStateDecimal(state="gap", raw=raw, gap_reason="invalid_decimal")
    if not val.is_finite():
        return FourStateDecimal(state="gap", raw=raw, gap_reason="non_finite_decimal")
    if val == 0:
        return FourStateDecimal(state="zero", value=Decimal("0"), raw=raw)
    return FourStateDecimal(state="present", value=val, raw=raw)


def make_address(
    *,
    part: str,
    ref: str,
    path: str,
    snap: str = "offline",
    rev: str = "r1",
    space: str = "estimates",
) -> dict[str, Any]:
    """Construct a valid `address/1` provenance record."""
    return {
        "v": 1,
        "space": space,
        "rev": rev,
        "snap": snap,
        "part": part,
        "ref": ref,
        "selector": {"kind": "record", "path": [path]},
    }
