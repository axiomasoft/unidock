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


@dataclass(frozen=True)
class ParsedRowSpec:
    pos: str | None
    code: str | None
    name: str
    unit: str | None
    qty_raw: Any
    price_raw: Any
    total_raw: Any
    src_loc: str
    address: dict[str, Any] | None
    resources: Sequence[dict[str, Any]] = ()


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
    fmt = (
        str(meta.get("source_format") or meta.get("format") or meta.get("extension") or "")
        .strip()
        .casefold()
        .lstrip(".")
    )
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
    spec: ParsedRowSpec,
    unit_aliases: Mapping[str, Sequence[str]] | None,
    page: int,
    sheet_name: str | None,
) -> dict[str, Any]:
    q_val, q_st = _four_state_pair(spec.qty_raw)
    p_val, p_st = _four_state_pair(spec.price_raw)
    t_val, t_st = _four_state_pair(spec.total_raw)
    u_base, u_mult, _ = normalize_unit(spec.unit, unit_aliases)
    return {
        "row_index": row_index,
        "row_type": "item",
        "section_id": None,
        "section_title": None,
        "heading_path": [],
        "source_position_number": spec.pos,
        "code": spec.code,
        "name": spec.name,
        "unit": spec.unit,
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
        "resources": list(spec.resources),
        "cell_states": {
            "pos": "present" if spec.pos else "absent",
            "code": "present" if spec.code else "absent",
            "name": "present" if spec.name else "empty",
            "unit": "present" if spec.unit else "absent",
            "qty": q_st,
            "price_base": "absent",
            "price": p_st,
            "total_base": "absent",
            "total": t_st,
        },
        "quality": None,
        "page": page,
        "row": row_index,
        "source_location": spec.src_loc,
        "source_sheet_name": sheet_name,
        "address": spec.address,
    }


def _sheet_name(block: DomainBlock) -> str | None:
    if isinstance(block.metadata, Mapping) and block.metadata.get("sheet_name"):
        return str(block.metadata["sheet_name"])
    return None


def _build_parsed_estimate_from_rows(
    *,
    parser_id: str,
    block: DomainBlock,
    weights: Mapping[str, Any],
    unit_aliases: Mapping[str, Sequence[str]] | None,
    ordinal: int,
    title: str,
    passport_updates: Mapping[str, Any],
    row_specs: Sequence[ParsedRowSpec],
    gaps: Sequence[Mapping[str, Any]],
    attributes: Mapping[str, Any],
    sections: Sequence[Mapping[str, Any]] = (),
    totals: Sequence[Mapping[str, Any]] = (),
    top_updates: Mapping[str, Any] | None = None,
) -> RawDispatchResult:
    sheet = _sheet_name(block)
    est = new_estimate(weights, ordinal, title, block.page, block.address, 1.0, source_sheet_name=sheet)
    if top_updates:
        est.update(top_updates)
    est["passport"].update(passport_updates)
    est["passport"]["analysis_track"] = "track1_native"
    gap_dicts = tuple(dict(g) for g in gaps)
    est["gaps"].extend(gap_dicts)
    for idx, spec in enumerate(row_specs):
        rec = _make_item_record(row_index=idx, spec=spec, unit_aliases=unit_aliases, page=block.page, sheet_name=sheet)
        est["rows"].append(rec)
        est["items"].append(rec)
    if sections:
        est["sections"] = list(sections)
    if totals:
        est["totals"] = list(totals)
    est["rows_extracted"] = len(est["items"])
    est["rows_expected"] = len(est["items"])
    est["attributes"] = {"raw_parser": parser_id, **dict(attributes)}
    return RawDispatchResult(parser_id, (est,), gap_dicts)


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
        return RawDispatchResult(
            "gge", (), ({"reason": "raw_payload_missing", "page": block.page, "block_id": block.block_id},)
        )
    fmt, fname = _meta_format_hints(block)
    parsed = parse_gge_xml(payload, part=block.block_id, is_mge=(fmt == "mge" or fname.endswith(".mge")))
    extras = parsed.to_dict()
    specs = [
        ParsedRowSpec(
            pos=str(item.get("index") or idx + 1),
            code=item.get("code"),
            name=str(item.get("name") or ""),
            unit=item.get("unit"),
            qty_raw=item.get("quantity"),
            price_raw=item.get("price"),
            total_raw=item.get("total"),
            src_loc=f"gge:{block.block_id}:row:{idx + 1}",
            address=item.get("address") or block.address,
        )
        for idx, item in enumerate(parsed.items)
    ]
    summary_tree = extras.get("summary_tree")
    totals = summary_tree["totals"] if isinstance(summary_tree, Mapping) and summary_tree.get("totals") else ()
    return _build_parsed_estimate_from_rows(
        parser_id="gge",
        block=block,
        weights=weights,
        unit_aliases=unit_aliases,
        ordinal=ordinal,
        title=parsed.doc_kind,
        passport_updates={
            "source_format": "gge_xml",
            "schema_profile": parsed.profile,
            "schema_version": parsed.schema_version,
            "estimate_type": parsed.doc_kind,
        },
        row_specs=specs,
        gaps=parsed.gaps,
        sections=extras.get("sections") or (),
        totals=totals,
        attributes={
            "schema_family": extras.get("schema_family"),
            "encoding": extras.get("encoding"),
            "summary_tree": summary_tree,
            "homoglyphs_normalized": extras.get("homoglyphs_normalized", []),
        },
    )


def _parse_gsfx(
    block: DomainBlock,
    weights: Mapping[str, Any],
    unit_aliases: Mapping[str, Sequence[str]] | None,
    ordinal: int,
) -> RawDispatchResult:
    payload = _extract_raw_payload(block)
    if not isinstance(payload, bytes):
        return RawDispatchResult(
            "gsfx", (), ({"reason": "gsfx_bytes_required", "page": block.page, "block_id": block.block_id},)
        )
    parsed = parse_gsfx_bytes(payload, part=block.block_id)
    extras = parsed.to_dict()
    specs = []
    for idx, pos in enumerate(parsed.positions):
        attrs = pos.get("attributes") or {}
        q_val = (pos.get("quantities") or [{}])[0].get("value") if pos.get("quantities") else None
        itog = pos.get("itog")
        specs.append(
            ParsedRowSpec(
                pos=str(pos.get("position_number") or pos.get("row") or idx + 1),
                code=pos.get("code") or attrs.get("Code"),
                name=str(pos.get("name") or attrs.get("Caption") or ""),
                unit=pos.get("unit") or attrs.get("Unit"),
                qty_raw=q_val,
                price_raw=None,
                total_raw=itog.get("total_curr") if isinstance(itog, Mapping) else None,
                src_loc=f"gsfx:{block.block_id}:row:{idx + 1}",
                address=pos.get("address") or block.address,
                resources=pos.get("resources") or (),
            )
        )
    return _build_parsed_estimate_from_rows(
        parser_id="gsfx",
        block=block,
        weights=weights,
        unit_aliases=unit_aliases,
        ordinal=ordinal,
        title=parsed.properties.get("Title") or "GSFX",
        passport_updates={"source_format": "gsfx"},
        row_specs=specs,
        gaps=parsed.gaps,
        sections=extras.get("chapters") or (),
        totals=extras.get("totals") or (),
        attributes={
            "properties": parsed.properties,
            "catalog": list(parsed.catalog),
            "attachments": extras.get("attachments", []),
        },
    )


def _parse_fns(
    block: DomainBlock,
    weights: Mapping[str, Any],
    unit_aliases: Mapping[str, Sequence[str]] | None,
    ordinal: int,
) -> RawDispatchResult:
    payload = _extract_raw_payload(block)
    if payload is None:
        return RawDispatchResult(
            "fns", (), ({"reason": "raw_payload_missing", "page": block.page, "block_id": block.block_id},)
        )
    parsed = parse_fns_xml(payload, part=block.block_id)
    specs = [
        ParsedRowSpec(
            pos=str(row.get("row") or idx + 1),
            code=None,
            name=str(row.get("name") or ""),
            unit=row.get("unit_code"),
            qty_raw=row.get("quantity"),
            price_raw=row.get("price"),
            total_raw=row.get("total"),
            src_loc=f"fns:{block.block_id}:row:{idx + 1}",
            address=row.get("address") or block.address,
        )
        for idx, row in enumerate(parsed.rows)
    ]
    return _build_parsed_estimate_from_rows(
        parser_id="fns",
        block=block,
        weights=weights,
        unit_aliases=unit_aliases,
        ordinal=ordinal,
        title=parsed.profile,
        top_updates={"document_number": parsed.document_number, "document_date": parsed.document_date},
        passport_updates={"source_format": "fns_xml", "schema_profile": parsed.profile, "knd": parsed.knd},
        row_specs=specs,
        gaps=parsed.gaps,
        attributes={"form_version": parsed.form_version},
    )


def _parse_arps(
    block: DomainBlock,
    weights: Mapping[str, Any],
    unit_aliases: Mapping[str, Sequence[str]] | None,
    ordinal: int,
) -> RawDispatchResult:
    payload = _extract_raw_payload(block)
    if payload is None:
        return RawDispatchResult(
            "arps", (), ({"reason": "raw_payload_missing", "page": block.page, "block_id": block.block_id},)
        )
    parsed = parse_arps_1_10(payload, part=block.block_id)
    specs = [
        ParsedRowSpec(
            pos=row.get("position"),
            code=row.get("code"),
            name=str(row.get("name") or ""),
            unit=row.get("unit"),
            qty_raw=row.get("quantity"),
            price_raw=row.get("price"),
            total_raw=row.get("total"),
            src_loc=f"arps:{block.block_id}:line:{row.get('line', idx + 1)}",
            address=row.get("address") or block.address,
        )
        for idx, row in enumerate(parsed.rows)
    ]
    return _build_parsed_estimate_from_rows(
        parser_id="arps",
        block=block,
        weights=weights,
        unit_aliases=unit_aliases,
        ordinal=ordinal,
        title="ARPS 1.10",
        passport_updates={"source_format": "arps_1_10", "encoding": parsed.encoding},
        row_specs=specs,
        gaps=parsed.diagnostics,
        attributes={"signature_ok": parsed.signature_ok, "encoding": parsed.encoding},
    )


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
                    gaps=(
                        {
                            "reason": "raw_parser_error",
                            "parser_id": entry.parser_id,
                            "page": block.page,
                            "block_id": block.block_id,
                            "source_sheet_name": _sheet_name(block),
                            "message": f"{type(exc).__name__}: {exc}",
                            "address": block.address,
                        },
                    ),
                )
        return None


_DEFAULT_RAW_DISPATCHER: RawEstimateDispatcher | None = None


def default_raw_dispatcher() -> RawEstimateDispatcher:
    global _DEFAULT_RAW_DISPATCHER
    if _DEFAULT_RAW_DISPATCHER is None:
        _DEFAULT_RAW_DISPATCHER = RawEstimateDispatcher(
            entries=(
                RawParserEntry("gsfx", _matches_gsfx, _parse_gsfx),
                RawParserEntry("gge", _matches_gge, _parse_gge),
                RawParserEntry("fns", _matches_fns, _parse_fns),
                RawParserEntry("arps", _matches_arps, _parse_arps),
            )
        )
    return _DEFAULT_RAW_DISPATCHER
