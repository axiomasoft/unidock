"""ARPS 1.10 parser (CP866/CP1251, signature `1#АРПС 1.10#`, zero regex, exact Decimal)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from extensions.estimates.parsers.xml_common import (
    decode_legacy_text,
    make_address,
    parse_four_state_decimal,
)

ARPS_SIGNATURE = "1#АРПС 1.10#"


@dataclass(frozen=True)
class ParsedArps:
    encoding: str
    signature_ok: bool
    header_fields: tuple[str, ...]
    rows: tuple[dict[str, Any], ...]
    diagnostics: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "encoding": self.encoding,
            "signature_ok": self.signature_ok,
            "header_fields": list(self.header_fields),
            "rows": list(self.rows),
            "diagnostics": list(self.diagnostics),
        }


def _field(fields: list[str], idx: int) -> str | None:
    if idx >= len(fields):
        return None
    return fields[idx]


def parse_arps_1_10(
    raw: bytes | str,
    *,
    encoding: str | None = None,
    part: str = "arps",
    snap: str = "offline",
) -> ParsedArps:
    """Parse ARPS 1.10 (`#`-delimited records) preserving absent vs explicit `0`.

    Empty numeric fields remain `state = "absent"` and emit `arps_empty_coerced_zero`
    diagnostics instead of silently substituting `0`.
    """
    if isinstance(raw, (bytes, bytearray)):
        text, used_enc = decode_legacy_text(raw, preferred=encoding)
    else:
        text, used_enc = raw, encoding or "utf-8"

    lines = [ln.rstrip("\r") for ln in text.splitlines() if ln.strip()]
    if not lines:
        return ParsedArps(used_enc, False, (), (), ({"reason": "arps_empty_file"},))

    first = lines[0]
    sig_ok = first.startswith(ARPS_SIGNATURE)
    diagnostics: list[dict[str, Any]] = []
    if not sig_ok:
        diagnostics.append(
            {
                "reason": "arps_invalid_signature",
                "raw": first[:64],
                "address": make_address(part=part, ref="line1", path="/line[1]", snap=snap),
            }
        )
    header_fields = tuple(first.split("#"))
    rows: list[dict[str, Any]] = []

    for line_no, line in enumerate(lines[1:], start=2):
        fields = line.split("#")
        rec_type = fields[0].strip()
        if rec_type != "20":
            continue
        addr = make_address(part=part, ref=f"line{line_no}", path=f"/line[{line_no}]", snap=snap)
        # Standard ARPS 1.10 record `20#pos#code#name#unit#qty#price#...`
        qty_raw = _field(fields, 5)
        price_raw = _field(fields, 6)
        total_raw = _field(fields, 7)
        qty = _parse_arps_numeric(qty_raw, "quantity", line_no, addr, diagnostics)
        price = _parse_arps_numeric(price_raw, "price", line_no, addr, diagnostics)
        total = _parse_arps_numeric(total_raw, "total", line_no, addr, diagnostics)
        rows.append(
            {
                "line": line_no,
                "record_type": rec_type,
                "position": _field(fields, 1),
                "code": _field(fields, 2),
                "name": _field(fields, 3),
                "unit": _field(fields, 4),
                "quantity": qty,
                "price": price,
                "total": total,
                "address": addr,
            }
        )

    return ParsedArps(
        encoding=used_enc,
        signature_ok=sig_ok,
        header_fields=header_fields,
        rows=tuple(rows),
        diagnostics=tuple(diagnostics),
    )


def _parse_arps_numeric(
    raw: str | None,
    field_name: str,
    line_no: int,
    addr: dict[str, Any],
    diagnostics: list[dict[str, Any]],
) -> dict[str, Any]:
    if raw is None or raw.strip() == "":
        diagnostics.append(
            {
                "reason": "arps_empty_coerced_zero",
                "field": field_name,
                "line": line_no,
                "address": addr,
            }
        )
        return {"state": "absent"}
    return parse_four_state_decimal(raw).to_dict()
