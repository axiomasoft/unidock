"""Shared safe XML/text decoding, Decimal 4-state helpers, and address/1 provenance (zero regex)."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from typing import Any
import xml.etree.ElementTree as ET


def safe_parse_xml(raw: bytes | str) -> ET.Element:
    """Parse XML strictly rejecting DTD/ENTITY declarations."""
    text = decode_legacy_text(raw)[0] if isinstance(raw, (bytes, bytearray)) else raw
    upper = text.upper()
    if "<!DOCTYPE" in upper or "<!ENTITY" in upper:
        raise ValueError("xml_dtd_forbidden")
    return ET.fromstring(text)


def decode_legacy_text(raw: bytes | bytearray, *, preferred: str | None = None) -> tuple[str, str]:
    """Decode UTF-8, UTF-16, Windows-1251, or CP866 deterministically without regex."""
    data = bytes(raw)
    if data.startswith(b"\xef\xbb\xbf"):
        return data[3:].decode("utf-8"), "utf-8"
    if data.startswith(b"\xff\xfe"):
        return data[2:].decode("utf-16-le"), "utf-16-le"
    if data.startswith(b"\xfe\xff"):
        return data[2:].decode("utf-16-be"), "utf-16-be"
    if preferred:
        return data.decode(preferred), preferred
    head = data[:256].lower()
    if b"windows-1251" in head or b"cp1251" in head:
        return data.decode("windows-1251"), "windows-1251"
    if b"cp866" in head or b"ibm866" in head:
        return data.decode("cp866"), "cp866"
    try:
        return data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        pass
    cp1251 = data.decode("windows-1251")
    cp866 = data.decode("cp866")
    # Box-drawing characters in cp866 usually mean the bytes are actually windows-1251.
    box_866 = sum(1 for ch in cp866 if "\u2500" <= ch <= "\u259f")
    box_1251 = sum(1 for ch in cp1251 if "\u2500" <= ch <= "\u259f")
    cyr_1251 = sum(1 for ch in cp1251 if "\u0400" <= ch <= "\u04ff")
    cyr_866 = sum(1 for ch in cp866 if "\u0400" <= ch <= "\u04ff")
    if box_866 > box_1251 or (box_866 == box_1251 and cyr_1251 >= cyr_866):
        return cp1251, "windows-1251"
    return cp866, "cp866"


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
