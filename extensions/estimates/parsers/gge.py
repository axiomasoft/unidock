"""Versioned GGE/MGE XML parser covering all 8 federal schema families, homoglyphs, and SummaryTree."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from extensions.estimates.parsers.gge_summary import build_gge_summary_tree
from extensions.estimates.parsers.xml_common import (
    DEFAULT_CYRILLIC_HOMOGLYPH_POLICY,
    HomoglyphPolicy,
    local_tag,
    make_address,
    parse_four_state_decimal,
    safe_parse_xml_with_audit,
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
    "ObjectEstimateCalculation": "os",
    "SummaryEstimate": "ssr",
    "SummaryEstimateCalculation": "ssr",
    "CostSummary": "svodka_zatrat",
    "CostsSummary": "svodka_zatrat",
    "SvodkaZatrat": "svodka_zatrat",
    "BillOfQuantities": "vor",
    "VOR": "vor",
    "StatementOfVolumes": "vor",
    "ComparativeStatement": "svor",
    "MarketAnalysis": "ka",
    "ConjunctureAnalysis": "ka",
    "ExplanatoryNote": "pz",
    "PZ": "pz",
}


@dataclass(frozen=True)
class GgeFamilySpec:
    family_id: str
    root_tags: tuple[str, ...]
    item_tags: tuple[str, ...]
    section_tags: tuple[str, ...]


GGE_FAMILY_REGISTRY: tuple[GgeFamilySpec, ...] = (
    GgeFamilySpec(
        "gge_bim",
        ("LocalEstimateBaseIndexMethod",),
        ("Item", "Position", "Row", "WorkItem"),
        ("Section", "SubSection", "Chapter"),
    ),
    GgeFamilySpec(
        "gge_rim",
        ("LocalEstimateResourceIndexMethod", "LocalEstimate"),
        ("Item", "Position", "Row", "WorkItem"),
        ("Section", "SubSection", "Chapter"),
    ),
    GgeFamilySpec(
        "gge_vor",
        ("BillOfQuantities", "VOR", "StatementOfVolumes"),
        ("Item", "Position", "Row", "WorkItem", "VolumeRow"),
        ("Section", "SubSection"),
    ),
    GgeFamilySpec(
        "gge_market_analysis",
        ("MarketAnalysis", "ConjunctureAnalysis"),
        ("Item", "Position", "Offer", "SupplierOffer", "Resource", "Material"),
        ("Section", "Group", "Category"),
    ),
    GgeFamilySpec(
        "gge_object_estimate",
        ("ObjectEstimate", "ObjectEstimateCalculation"),
        ("Item", "Position", "Row", "EstimateRef", "LocalEstimateRef"),
        ("Section", "Chapter"),
    ),
    GgeFamilySpec(
        "gge_summary_estimate",
        ("SummaryEstimate", "SummaryEstimateCalculation"),
        ("Item", "Position", "Row", "CostRow", "ObjectEstimateRef"),
        ("Chapter", "Section"),
    ),
    GgeFamilySpec(
        "gge_costs_summary",
        ("CostSummary", "CostsSummary", "SvodkaZatrat"),
        ("Item", "Position", "Row", "CostRow", "Line"),
        ("Chapter", "Section"),
    ),
    GgeFamilySpec(
        "gge_explanatory_note",
        ("ExplanatoryNote", "PZ"),
        ("Indicator", "Parameter", "TEPRow", "Item", "Document"),
        ("Section", "Chapter", "GeneralInformation", "TechnicalIndicators"),
    ),
)

_FAMILY_BY_ROOT: Mapping[str, GgeFamilySpec] = {tag: spec for spec in GGE_FAMILY_REGISTRY for tag in spec.root_tags}


@dataclass(frozen=True)
class ParsedGgeDocument:
    profile: str
    schema_version: str
    doc_kind: str
    items: tuple[dict[str, Any], ...]
    gaps: tuple[dict[str, Any], ...]
    schema_family: str = "gge_unknown"
    encoding: str = "utf-8"
    sections: tuple[dict[str, Any], ...] = ()
    summary_tree: dict[str, Any] = field(default_factory=dict)
    homoglyphs_normalized: tuple[dict[str, str], ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile": self.profile,
            "schema_family": self.schema_family,
            "schema_version": self.schema_version,
            "doc_kind": self.doc_kind,
            "encoding": self.encoding,
            "items": list(self.items),
            "sections": list(self.sections),
            "summary_tree": dict(self.summary_tree),
            "homoglyphs_normalized": list(self.homoglyphs_normalized),
            "metadata": dict(self.metadata),
            "gaps": list(self.gaps),
        }


def _infer_schema_location(root: ET.Element) -> tuple[str, str]:
    raw_loc = ""
    for attr_name, attr_val in root.attrib.items():
        if local_tag(attr_name) in ("noNamespaceSchemaLocation", "schemaLocation") and attr_val.strip():
            raw_loc = attr_val
            break
    if not raw_loc:
        return "", ""
    xsd_tokens = [tok for tok in raw_loc.split() if tok.casefold().endswith(".xsd")]
    if not xsd_tokens:
        return "", ""
    basename = xsd_tokens[-1].replace("\\", "/").rsplit("/", 1)[-1]
    name = basename[:-4]
    if "-" not in name:
        return name, ""
    stem, raw_ver = name.rsplit("-", 1)
    if any(ch.isdigit() for ch in raw_ver):
        return stem, raw_ver.replace("_", ".")
    return name, ""


def _find_version(root: ET.Element) -> str:
    for attr_name in ("version", "SchemaVersion", "schemaVersion"):
        val = root.attrib.get(attr_name)
        if val:
            return val.strip()
    for elem in root.iter():
        tag = local_tag(elem.tag)
        if tag in ("SchemaVersion", "Version", "FileVersion") and elem.text and elem.text.strip():
            return elem.text.strip()
    return _infer_schema_location(root)[1]


def _child_text(elem: ET.Element, *names: str) -> str | None:
    name_set = set(names)
    for child in elem:
        if local_tag(child.tag) in name_set:
            return "" if child.text is None else child.text
    for name in names:
        if name in elem.attrib:
            return elem.attrib[name]
    return None


def _resolve_family(root: ET.Element, root_name: str, doc_kind: str) -> GgeFamilySpec | None:
    if root_name == "LocalEstimate":
        method_hint = (_child_text(root, "CalcMethod", "Method") or "").casefold()
        if "base" in method_hint or "bim" in method_hint or "бим" in method_hint:
            return _FAMILY_BY_ROOT["LocalEstimateBaseIndexMethod"]
    return _FAMILY_BY_ROOT.get(root_name)


def _resolve_profile(
    version: str, is_mge: bool, root_name: str, part: str, snap: str, gaps: list[dict[str, Any]]
) -> str:
    if version == "3.02" and not is_mge:
        gaps.append(
            {
                "reason": "gge_unsupported_federal_version_3_02",
                "detail": "No federal GGE XSD version 3.02 exists; latest federal estimate schema is 3.01.",
                "address": make_address(part=part, ref="root", path=f"/{root_name}[1]", snap=snap),
            }
        )
        return "gge_unsupported_3_02"
    if version in SUPPORTED_GGE_PROFILES:
        return SUPPORTED_GGE_PROFILES[version]
    if is_mge:
        gaps.append(
            {
                "reason": "mge_unrecognized_version",
                "detail": f"Regional .mge version {version!r} is outside pinned 1.09.13",
                "address": make_address(part=part, ref="root", path=f"/{root_name}[1]", snap=snap),
            }
        )
        return "mge_regional_unknown"
    gaps.append(
        {
            "reason": "gge_unrecognized_version",
            "detail": f"Schema version {version!r} is not in offline registry",
            "address": make_address(part=part, ref="root", path=f"/{root_name}[1]", snap=snap),
        }
    )
    return "gge_unrecognized"


def _extract_sections(
    root: ET.Element,
    root_name: str,
    spec: GgeFamilySpec | None,
    part: str,
    snap: str,
) -> list[dict[str, Any]]:
    sec_tags = set(spec.section_tags if spec else ("Section", "SubSection", "Chapter"))
    sections: list[dict[str, Any]] = []
    idx = 0
    for elem in root.iter():
        tag = local_tag(elem.tag)
        if tag not in sec_tags:
            continue
        idx += 1
        title = (_child_text(elem, "Name", "Title", "Caption") or tag).strip()
        number = _child_text(elem, "Number", "Code", "Num")
        sections.append(
            {
                "section_id": f"sec_{idx}",
                "parent_id": None,
                "position": idx,
                "title": title,
                "number": number.strip() if number else None,
                "depth": 2 if tag == "SubSection" else 1,
                "heading_path": [title],
                "start_row": None,
                "end_row": None,
                "declared_subtotal": None,
                "computed_subtotal": None,
                "address": make_address(part=part, ref=f"sec{idx}", path=f"/{root_name}[1]/{tag}[{idx}]", snap=snap),
            }
        )
    return sections


_ITEM_PAYLOAD_TAGS = frozenset({"Cost", "Material", "Equipment", "Machine", "Work"})


def _unwrap_item_payload(elem: ET.Element) -> ET.Element:
    if local_tag(elem.tag) != "Item":
        return elem
    if _child_text(elem, "Code", "Name", "Caption", "Title", "Description") is not None:
        return elem
    for child in elem:
        if local_tag(child.tag) in _ITEM_PAYLOAD_TAGS:
            return child
    return elem


def _extract_total_text(payload: ET.Element) -> str | None:
    direct = _child_text(payload, "Total", "TotalCurr", "PriceTotalCur", "Cost", "Sum")
    if direct is not None:
        return direct
    for child in payload:
        if local_tag(child.tag) == "Totals":
            return _child_text(child, "PriceCur", "PriceCurr", "Total", "TotalCurr")
    return None


def _extract_items(
    root: ET.Element,
    root_name: str,
    spec: GgeFamilySpec | None,
    part: str,
    snap: str,
) -> list[dict[str, Any]]:
    item_tags = set(spec.item_tags if spec else ("Item", "Position", "Row", "WorkItem"))
    items: list[dict[str, Any]] = []
    idx = 0
    for elem in root.iter():
        tag = local_tag(elem.tag)
        if tag not in item_tags:
            continue
        idx += 1
        payload = _unwrap_item_payload(elem)
        code = _child_text(payload, "Code", "Justification", "Cipher", "SupplierINN")
        name = _child_text(payload, "Name", "Caption", "Title", "Description")
        unit = _child_text(payload, "Unit", "MeasureUnit")
        qty = parse_four_state_decimal(
            _child_text(payload, "Quantity", "QuantityTotal", "Consumption", "Volume", "Amount", "Value")
        )
        price = parse_four_state_decimal(
            _child_text(payload, "UnitPrice", "PriceCurr", "PriceCur", "Price", "CurrentPrice", "OfferPrice")
        )
        total = parse_four_state_decimal(_extract_total_text(payload))
        path = f"/{root_name}[1]/{tag}[{idx}]"
        rec: dict[str, Any] = {
            "index": idx,
            "tag": tag,
            "code": code,
            "name": name,
            "unit": unit,
            "quantity": qty.to_dict(),
            "price": price.to_dict(),
            "total": total.to_dict(),
            "address": make_address(part=part, ref=f"row{idx}", path=path, snap=snap),
        }
        is_ret = _child_text(payload, "IsReturnMat")
        if is_ret is not None:
            rec["is_return_material"] = is_ret.strip().casefold() == "true"
        if spec and spec.family_id == "gge_market_analysis":
            rec["supplier"] = _child_text(payload, "Supplier", "SupplierName", "Company")
        items.append(rec)
    return items


def parse_gge_xml(
    raw: bytes | str,
    *,
    part: str = "gge",
    snap: str = "offline",
    is_mge: bool = False,
    normalize_homoglyphs: bool = True,
    homoglyph_policy: HomoglyphPolicy = DEFAULT_CYRILLIC_HOMOGLYPH_POLICY,
) -> ParsedGgeDocument:
    """Parse federal GGE XML (all 8 families) and regional `.mge` without regexes or floats."""
    root, encoding, homoglyphs = safe_parse_xml_with_audit(
        raw,
        normalize_homoglyphs=normalize_homoglyphs,
        homoglyph_policy=homoglyph_policy,
    )
    root_name = local_tag(root.tag)
    schema_stem = _infer_schema_location(root)[0]
    lookup_name = schema_stem if (root_name == "Construction" and schema_stem) else root_name
    version = _find_version(root)
    doc_kind = FEDERAL_ROOT_DOC_KINDS.get(lookup_name, lookup_name.lower())
    spec = _resolve_family(root, lookup_name, doc_kind)
    schema_family = spec.family_id if spec is not None else "gge_unknown"
    gaps: list[dict[str, Any]] = []
    profile = _resolve_profile(version, is_mge, root_name, part, snap, gaps)
    if doc_kind == "svor":
        gaps.append(
            {
                "reason": "gge_svor_no_official_xsd",
                "detail": "No official MinStroy XSD exists for SVOR.",
                "address": make_address(part=part, ref="root", path=f"/{root_name}[1]", snap=snap),
            }
        )
    sections = _extract_sections(root, root_name, spec, part, snap)
    items = _extract_items(root, root_name, spec, part, snap)
    summary_tree = build_gge_summary_tree(root, root_name=root_name, part=part, snap=snap)
    metadata = {
        "root_tag": root_name,
        "schema_family": schema_family,
        "encoding": encoding,
        "object_name": _child_text(root, "ObjectName", "Name", "ProjectName"),
    }
    return ParsedGgeDocument(
        profile=profile,
        schema_version=version,
        doc_kind=doc_kind,
        items=tuple(items),
        gaps=tuple(gaps),
        schema_family=schema_family,
        encoding=encoding,
        sections=tuple(sections),
        summary_tree=summary_tree.to_dict(),
        homoglyphs_normalized=homoglyphs,
        metadata=metadata,
    )
