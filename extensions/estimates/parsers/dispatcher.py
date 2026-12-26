"""Auto-dispatcher registry for raw estimate parsers (`gsfx`, `gge`, `fns`, `arps`).

Zero regex imports, exact Decimal, strict 4-state preservation, fail-closed on malformed payloads.
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from adapters.extensions.base import DomainBlock

from extensions.estimates.engine.records import new_estimate
from extensions.estimates.normalization.units import normalize_unit
from extensions.estimates.parsers.arps import ARPS_SIGNATURE, parse_arps_1_10
from extensions.estimates.parsers.fns import parse_fns_xml
from extensions.estimates.parsers.gge import parse_gge_xml
from extensions.estimates.parsers.gsfx import parse_gsfx_bytes

_GGE_ROOT_MARKERS = (
    "LocalEstimateResourceIndexMethod",
    "LocalEstimateBaseIndexMethod",
    "LocalEstimate",
    "ObjectEstimate",
    "SummaryEstimate",
    "CostSummary",
    "CostsSummary",
    "SvodkaZatrat",
    "BillOfQuantities",
    "ComparativeStatement",
    "MarketAnalysis",
    "ExplanatoryNote",
)
_FNS_MARKERS = ("АктВыпРаб", "СправкаСтоимРаб", "СвСчФакт", 'КНД="1175001"', 'КНД="1175002"', 'КНД="1115131"')


@dataclass(frozen=True)
class RawDispatchResult:
    parser_id: str
    estimates: tuple[dict[str, Any], ...]
    gaps: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class RawParserEntry:
    parser_id: str
    matches: Callable[[DomainBlock], bool]
    parse: Callable[
        [DomainBlock, Mapping[str, Any], Mapping[str, Sequence[str]] | None, int],
        RawDispatchResult,
    ]


def _extract_raw_payload(block: DomainBlock) -> bytes | str | None:
    meta = block.metadata if isinstance(block.metadata, Mapping) else {}
    if isinstance(meta.get("raw_bytes"), (bytes, bytearray)):
        return bytes(meta["raw_bytes"])
    if isinstance(meta.get("raw_base64"), str) and meta["raw_base64"].strip():
        return base64.b64decode(meta["raw_base64"])
    for key in ("raw_xml", "raw_text", "raw_payload"):
        val = meta.get(key)
        if isinstance(val, str) and val.strip():
            return val
        if isinstance(val, (bytes, bytearray)):
            return bytes(val)
    if block.text and block.text.strip():
        return block.text
    return None


def _meta_format_hints(block: DomainBlock) -> tuple[str, str]:
    meta = block.metadata if isinstance(block.metadata, Mapping) else {}
    fmt = str(meta.get("source_format") or meta.get("format") or meta.get("extension") or "").strip().casefold().lstrip(".")
    fname = str(meta.get("filename") or meta.get("sheet_name") or "").strip().casefold()
    return fmt, fname


def _four_state_pair(val: Any) -> tuple[str | None, str]:
    if not isinstance(val, Mapping):
        return None, "absent"
    state = str(val.get("state") or "absent")
    if state == "empty_string":
        return None, "empty"
    if state == "zero":
        return str(val.get("raw") or val.get("value") or "0"), "zero"
    if state == "present":
        return str(val.get("value") if val.get("value") is not None else val.get("raw") or ""), "present"
    if state == "gap":
        return None, "gap"
    return None, "absent"


def _make_item_record(
    *,
    row_index: int,
    pos: str | None,
    code: str | None,
    name: str,
    unit: str | None,
    qty_raw: Any,
    price_raw: Any,
    total_raw: Any,
    unit_aliases: Mapping[str, Sequence[str]] | None,
    page: int,
    src_loc: str,
    sheet_name: str | None,
    address: dict[str, Any] | None,
) -> dict[str, Any]:
    q_val, q_st = _four_state_pair(qty_raw)
    p_val, p_st = _four_state_pair(price_raw)
    t_val, t_st = _four_state_pair(total_raw)
    u_base, u_mult, _ = normalize_unit(unit, unit_aliases)
    cell_states = {
        "pos": "present" if pos else "absent",
        "code": "present" if code else "absent",
        "name": "present" if name else "empty",
        "unit": "present" if unit else "absent",
        "qty": q_st,
        "price_base": "absent",
        "price": p_st,
        "total_base": "absent",
        "total": t_st,
    }
    return {
        "row_index": row_index,
        "row_type": "item",
        "section_id": None,
        "section_title": None,
        "heading_path": [],
        "source_position_number": pos,
        "code": code,
        "name": name,
        "unit": unit,
        "unit_base": u_base,
        "unit_multiplier": str(u_mult),
        "quantity": q_val,
        "unit_price_base": None,
        "unit_price_curr": p_val,
        "total_price_base": None,
        "total_price_curr": t_val,
        "index_code": None,
        "index_value": None,
        "work_type_name": None,
        "is_deductible": False,
        "resources": [],
        "cell_states": cell_states,
        "quality": None,
        "page": page,
        "row": row_index,
        "source_location": src_loc,
        "source_sheet_name": sheet_name,
        "address": address,
    }


def _sheet_name(block: DomainBlock) -> str | None:
    if isinstance(block.metadata, Mapping) and block.metadata.get("sheet_name"):
        return str(block.metadata["sheet_name"])
    return None


def _matches_gsfx(block: DomainBlock) -> bool:
    fmt, fname = _meta_format_hints(block)
    if fmt == "gsfx" or fname.endswith(".gsfx"):
        return True
    payload = _extract_raw_payload(block)
    return isinstance(payload, bytes) and payload.startswith(b"PK\x03\x04") and fmt in ("gsfx", "grand")


def _matches_gge(block: DomainBlock) -> bool:
    fmt, fname = _meta_format_hints(block)
    if fmt in ("gge", "mge") or fname.endswith((".gge", ".mge")):
        return True
    payload = _extract_raw_payload(block)
    text = payload if isinstance(payload, str) else ""
    return "<" in text and any(marker in text for marker in _GGE_ROOT_MARKERS)


def _matches_fns(block: DomainBlock) -> bool:
    fmt, fname = _meta_format_hints(block)
    if fmt in ("fns", "fns_xml", "upd") or ("кс-2" in fname and fname.endswith(".xml")):
        return True
    payload = _extract_raw_payload(block)
    text = payload if isinstance(payload, str) else ""
    return "<Файл" in text and any(marker in text for marker in _FNS_MARKERS)


def _matches_arps(block: DomainBlock) -> bool:
    fmt, fname = _meta_format_hints(block)
    if fmt == "arps" or fname.endswith((".arp", ".arps")):
        return True
    payload = _extract_raw_payload(block)
    if isinstance(payload, str):
        return payload.lstrip().startswith(ARPS_SIGNATURE)
    return isinstance(payload, bytes) and (b"1#" in payload[:32] and b"1.10#" in payload[:64])


def _parse_gge(
    block: DomainBlock,
    weights: Mapping[str, Any],
    unit_aliases: Mapping[str, Sequence[str]] | None,
    ordinal: int,
) -> RawDispatchResult:
    payload = _extract_raw_payload(block)
    if payload is None:
        return RawDispatchResult("gge", (), ({"reason": "raw_payload_missing", "page": block.page, "block_id": block.block_id},))
    fmt, fname = _meta_format_hints(block)
    parsed = parse_gge_xml(payload, part=block.block_id, is_mge=(fmt == "mge" or fname.endswith(".mge")))
    sheet = _sheet_name(block)
    est = new_estimate(weights, ordinal, parsed.doc_kind, block.page, block.address, 1.0, source_sheet_name=sheet)
    est["passport"]["source_format"] = "gge_xml"
    est["passport"]["schema_profile"] = parsed.profile
    est["passport"]["schema_version"] = parsed.schema_version
    est["passport"]["estimate_type"] = parsed.doc_kind
    est["passport"]["analysis_track"] = "track1_native"
    est["gaps"].extend(dict(g) for g in parsed.gaps)
    for idx, item in enumerate(parsed.items):
        rec = _make_item_record(
            row_index=idx,
            pos=str(item.get("index") or idx + 1),
            code=item.get("code"),
            name=str(item.get("name") or ""),
            unit=item.get("unit"),
            qty_raw=item.get("quantity"),
            price_raw=item.get("price"),
            total_raw=item.get("total"),
            unit_aliases=unit_aliases,
            page=block.page,
            src_loc=f"gge:{block.block_id}:row:{idx + 1}",
            sheet_name=sheet,
            address=item.get("address") or block.address,
        )
        est["rows"].append(rec)
        est["items"].append(rec)
    extras = parsed.to_dict()
    if extras.get("sections"):
        est["sections"] = list(extras["sections"])
    if isinstance(extras.get("summary_tree"), Mapping) and extras["summary_tree"].get("totals"):
        est["totals"] = list(extras["summary_tree"]["totals"])
    est["rows_extracted"] = len(est["items"])
    est["rows_expected"] = len(est["items"])
    est["attributes"] = {
        "raw_parser": "gge",
        "schema_family": extras.get("schema_family"),
        "encoding": extras.get("encoding"),
        "summary_tree": extras.get("summary_tree"),
        "homoglyphs_normalized": extras.get("homoglyphs_normalized", []),
    }
    return RawDispatchResult("gge", (est,), parsed.gaps)


def _parse_gsfx(
    block: DomainBlock,
    weights: Mapping[str, Any],
    unit_aliases: Mapping[str, Sequence[str]] | None,
    ordinal: int,
) -> RawDispatchResult:
    payload = _extract_raw_payload(block)
    if not isinstance(payload, bytes):
        return RawDispatchResult("gsfx", (), ({"reason": "gsfx_bytes_required", "page": block.page, "block_id": block.block_id},))
    parsed = parse_gsfx_bytes(payload, part=block.block_id)
    sheet = _sheet_name(block)
    est = new_estimate(weights, ordinal, parsed.properties.get("Title") or "GSFX", block.page, block.address, 1.0, source_sheet_name=sheet)
    est["passport"]["source_format"] = "gsfx"
    est["passport"]["analysis_track"] = "track1_native"
    est["gaps"].extend(dict(g) for g in parsed.gaps)
    for idx, pos in enumerate(parsed.positions):
        attrs = pos.get("attributes") or {}
        q_val = (pos.get("quantities") or [{}])[0].get("value") if pos.get("quantities") else None
        rec = _make_item_record(
            row_index=idx,
            pos=str(pos.get("position_number") or pos.get("row") or idx + 1),
            code=pos.get("code") or attrs.get("Code"),
            name=str(pos.get("name") or attrs.get("Caption") or ""),
            unit=pos.get("unit") or attrs.get("Unit"),
            qty_raw=q_val,
            price_raw=None,
            total_raw=pos.get("itog", {}).get("total_curr") if isinstance(pos.get("itog"), Mapping) else None,
            unit_aliases=unit_aliases,
            page=block.page,
            src_loc=f"gsfx:{block.block_id}:row:{idx + 1}",
            sheet_name=sheet,
            address=pos.get("address") or block.address,
        )
        if pos.get("resources"):
            rec["resources"] = list(pos["resources"])
        est["rows"].append(rec)
        est["items"].append(rec)
    extras = parsed.to_dict()
    if extras.get("chapters"):
        est["sections"] = list(extras["chapters"])
    if extras.get("totals"):
        est["totals"] = list(extras["totals"])
    est["rows_extracted"] = len(est["items"])
    est["rows_expected"] = len(est["items"])
    est["attributes"] = {
        "raw_parser": "gsfx",
        "properties": parsed.properties,
        "catalog": list(parsed.catalog),
        "attachments": extras.get("attachments", []),
    }
    return RawDispatchResult("gsfx", (est,), parsed.gaps)


def _parse_fns(
    block: DomainBlock,
    weights: Mapping[str, Any],
    unit_aliases: Mapping[str, Sequence[str]] | None,
    ordinal: int,
) -> RawDispatchResult:
    payload = _extract_raw_payload(block)
    if payload is None:
        return RawDispatchResult("fns", (), ({"reason": "raw_payload_missing", "page": block.page, "block_id": block.block_id},))
    parsed = parse_fns_xml(payload, part=block.block_id)
    sheet = _sheet_name(block)
    est = new_estimate(weights, ordinal, parsed.profile, block.page, block.address, 1.0, source_sheet_name=sheet)
    est["document_number"] = parsed.document_number
    est["document_date"] = parsed.document_date
    est["passport"]["source_format"] = "fns_xml"
    est["passport"]["schema_profile"] = parsed.profile
    est["passport"]["knd"] = parsed.knd
    est["passport"]["analysis_track"] = "track1_native"
    est["gaps"].extend(dict(g) for g in parsed.gaps)
    for idx, row in enumerate(parsed.rows):
        rec = _make_item_record(
            row_index=idx,
            pos=str(row.get("row") or idx + 1),
            code=None,
            name=str(row.get("name") or ""),
            unit=row.get("unit_code"),
            qty_raw=row.get("quantity"),
            price_raw=row.get("price"),
            total_raw=row.get("total"),
            unit_aliases=unit_aliases,
            page=block.page,
            src_loc=f"fns:{block.block_id}:row:{idx + 1}",
            sheet_name=sheet,
            address=row.get("address") or block.address,
        )
        est["rows"].append(rec)
        est["items"].append(rec)
    est["rows_extracted"] = len(est["items"])
    est["rows_expected"] = len(est["items"])
    est["attributes"] = {"raw_parser": "fns", "form_version": parsed.form_version}
    return RawDispatchResult("fns", (est,), parsed.gaps)


def _parse_arps(
    block: DomainBlock,
    weights: Mapping[str, Any],
    unit_aliases: Mapping[str, Sequence[str]] | None,
    ordinal: int,
) -> RawDispatchResult:
    payload = _extract_raw_payload(block)
    if payload is None:
        return RawDispatchResult("arps", (), ({"reason": "raw_payload_missing", "page": block.page, "block_id": block.block_id},))
    parsed = parse_arps_1_10(payload, part=block.block_id)
    sheet = _sheet_name(block)
    est = new_estimate(weights, ordinal, "ARPS 1.10", block.page, block.address, 1.0, source_sheet_name=sheet)
    est["passport"]["source_format"] = "arps_1_10"
    est["passport"]["encoding"] = parsed.encoding
    est["passport"]["analysis_track"] = "track1_native"
    est["gaps"].extend(dict(d) for d in parsed.diagnostics)
    for idx, row in enumerate(parsed.rows):
        rec = _make_item_record(
            row_index=idx,
            pos=row.get("position"),
            code=row.get("code"),
            name=str(row.get("name") or ""),
            unit=row.get("unit"),
            qty_raw=row.get("quantity"),
            price_raw=row.get("price"),
            total_raw=row.get("total"),
            unit_aliases=unit_aliases,
            page=block.page,
            src_loc=f"arps:{block.block_id}:line:{row.get('line', idx + 1)}",
            sheet_name=sheet,
            address=row.get("address") or block.address,
        )
        est["rows"].append(rec)
        est["items"].append(rec)
    est["rows_extracted"] = len(est["items"])
    est["rows_expected"] = len(est["items"])
    est["attributes"] = {"raw_parser": "arps", "signature_ok": parsed.signature_ok, "encoding": parsed.encoding}
    return RawDispatchResult("arps", (est,), parsed.diagnostics)


class RawEstimateDispatcher:
    """Extensible registry dispatching raw estimate blocks to dedicated parsers."""

    def __init__(self, entries: Sequence[RawParserEntry] = ()) -> None:
        self._entries = tuple(entries)

    def dispatch(
        self,
        block: DomainBlock,
        weights: Mapping[str, Any],
        unit_aliases: Mapping[str, Sequence[str]] | None = None,
        *,
        start_ordinal: int = 1,
    ) -> RawDispatchResult | None:
        for entry in self._entries:
            if not entry.matches(block):
                continue
            try:
                return entry.parse(block, weights, unit_aliases, start_ordinal)
            except Exception as exc:
                return RawDispatchResult(
                    parser_id=entry.parser_id,
                    estimates=(),
                    gaps=({
                        "reason": "raw_parser_error",
                        "parser_id": entry.parser_id,
                        "page": block.page,
                        "block_id": block.block_id,
                        "source_sheet_name": _sheet_name(block),
                        "message": f"{type(exc).__name__}: {exc}",
                        "address": block.address,
                    },),
                )
        return None


def default_raw_dispatcher() -> RawEstimateDispatcher:
    return RawEstimateDispatcher(
        entries=(
            RawParserEntry("gsfx", _matches_gsfx, _parse_gsfx),
            RawParserEntry("gge", _matches_gge, _parse_gge),
            RawParserEntry("fns", _matches_fns, _parse_fns),
            RawParserEntry("arps", _matches_arps, _parse_arps),
        )
    )
