"""Versioned GGE/MGE XML parser (federal 3.01, КА 4.02, ПЗ 4.01, regional .mge 1.09.13)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
import xml.etree.ElementTree as ET

from extensions.estimates.parsers.xml_common import (
    local_tag,
    make_address,
    parse_four_state_decimal,
    safe_parse_xml,
)

SUPPORTED_GGE_PROFILES: dict[str, str] = {
    "3.01": "gge_federal_3_01",
    "4.02": "gge_ka_4_02",
    "4.01": "gge_pz_4_01",
    "1.09.13": "mge_regional_1_09_13",
}

FEDERAL_ROOT_DOC_KINDS: dict[str, str] = {
    "LocalEstimateResourceIndexMethod": "lsr_rim",
    "LocalEstimateBaseIndexMethod": "lsr_bim",
    "LocalEstimate": "lsr",
    "ObjectEstimate": "os",
    "SummaryEstimate": "ssr",
    "CostSummary": "svodka_zatrat",
    "BillOfQuantities": "vor",
    "ComparativeStatement": "svor",
    "MarketAnalysis": "ka",
    "ExplanatoryNote": "pz",
}


@dataclass(frozen=True)
class ParsedGgeDocument:
    profile: str
    schema_version: str
    doc_kind: str
    items: tuple[dict[str, Any], ...]
    gaps: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile": self.profile,
            "schema_version": self.schema_version,
            "doc_kind": self.doc_kind,
            "items": list(self.items),
            "gaps": list(self.gaps),
        }


def _find_version(root: ET.Element) -> str:
    for attr_name in ("version", "SchemaVersion", "schemaVersion"):
        val = root.attrib.get(attr_name)
        if val:
            return val.strip()
    for elem in root.iter():
        tag = local_tag(elem.tag)
        if tag in ("SchemaVersion", "Version", "FileVersion") and elem.text and elem.text.strip():
            return elem.text.strip()
    return ""


def _child_text(elem: ET.Element, *names: str) -> str | None:
    name_set = set(names)
    for child in elem:
        if local_tag(child.tag) in name_set:
            return "" if child.text is None else child.text
    for name in names:
        if name in elem.attrib:
            return elem.attrib[name]
    return None


def parse_gge_xml(
    raw: bytes | str,
    *,
    part: str = "gge",
    snap: str = "offline",
    is_mge: bool = False,
) -> ParsedGgeDocument:
    """Parse federal GGE XML and regional `.mge` documents without regexes or floats."""
    root = safe_parse_xml(raw)
    root_name = local_tag(root.tag)
    version = _find_version(root)
    doc_kind = FEDERAL_ROOT_DOC_KINDS.get(root_name, root_name.lower())
    gaps: list[dict[str, Any]] = []

    if version == "3.02" and not is_mge:
        gaps.append({
            "reason": "gge_unsupported_federal_version_3_02",
            "detail": "No federal GGE XSD version 3.02 exists; latest federal estimate schema is 3.01.",
            "address": make_address(part=part, ref="root", path=f"/{root_name}[1]", snap=snap),
        })
        profile = "gge_unsupported_3_02"
    elif version in SUPPORTED_GGE_PROFILES:
        profile = SUPPORTED_GGE_PROFILES[version]
    elif is_mge:
        profile = "mge_regional_unknown"
        gaps.append({
            "reason": "mge_unrecognized_version",
            "detail": f"Regional .mge version {version!r} is outside pinned 1.09.13",
            "address": make_address(part=part, ref="root", path=f"/{root_name}[1]", snap=snap),
        })
    else:
        profile = "gge_unrecognized"
        gaps.append({
            "reason": "gge_unrecognized_version",
            "detail": f"Schema version {version!r} is not in offline registry",
            "address": make_address(part=part, ref="root", path=f"/{root_name}[1]", snap=snap),
        })

    if doc_kind == "svor":
        gaps.append({
            "reason": "gge_svor_no_official_xsd",
            "detail": "No official MinStroy XSD exists for SVOR.",
            "address": make_address(part=part, ref="root", path=f"/{root_name}[1]", snap=snap),
        })

    items: list[dict[str, Any]] = []
    idx = 0
    for elem in root.iter():
        tag = local_tag(elem.tag)
        if tag not in ("Item", "Position", "Row", "WorkItem"):
            continue
        idx += 1
        code = _child_text(elem, "Code", "Justification", "Cipher")
        name = _child_text(elem, "Name", "Caption", "Title")
        unit = _child_text(elem, "Unit", "MeasureUnit")
        qty = parse_four_state_decimal(_child_text(elem, "Quantity", "Volume", "Amount"))
        price = parse_four_state_decimal(_child_text(elem, "UnitPrice", "PriceCurr", "Price"))
        total = parse_four_state_decimal(_child_text(elem, "Total", "TotalCurr", "Cost"))
        path = f"/{root_name}[1]/{tag}[{idx}]"
        items.append({
            "index": idx,
            "code": code,
            "name": name,
            "unit": unit,
            "quantity": qty.to_dict(),
            "price": price.to_dict(),
            "total": total.to_dict(),
            "address": make_address(part=part, ref=f"row{idx}", path=path, snap=snap),
        })
    return ParsedGgeDocument(
        profile=profile,
        schema_version=version,
        doc_kind=doc_kind,
        items=tuple(items),
        gaps=tuple(gaps),
    )
