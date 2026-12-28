"""Recursive GGE XML SummaryTree builder preserving exact Decimal 4-state values and address/1."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from extensions.estimates.parsers.xml_common import (
    local_tag,
    make_address,
    parse_four_state_decimal,
)

_SUMMARY_CONTAINERS = frozenset(
    {
        "EstimatePrice",
        "CostSummary",
        "Summary",
        "Totals",
        "SummaryTotals",
        "ChapterSummary",
        "SectionSummary",
        "Endings",
        "Footer",
    }
)

_SUMMARY_KIND_BY_TAG: Mapping[str, str] = {
    "Direct": "direct_costs",
    "DirectCosts": "direct_costs",
    "WorkersSalary": "labor",
    "Salary": "labor",
    "Machines": "machines",
    "MachinesSalary": "machinist_salary",
    "Materials": "materials",
    "Equipment": "equipment",
    "Overhead": "overhead",
    "Profit": "profit",
    "VAT": "vat",
    "Vat": "vat",
    "Tax": "vat",
    "Total": "grand_total",
    "GrandTotal": "grand_total",
    "Price": "subtotal_no_vat",
    "Subtotal": "subtotal_no_vat",
    "Returnable": "returnable_informational",
    "Reserve": "contingency_reserve",
    "Limited": "limited",
    "InputVatCompensation": "input_vat_compensation",
}

_LABEL_TAGS = ("Name", "Title", "Caption", "Label", "Description")
_BASE_VALUE_TAGS = ("PriceBase", "BaseValue", "TotalBase", "Base")
_CURR_VALUE_TAGS = ("PriceCurrent", "PriceCurr", "CurrentValue", "TotalCurr", "Total", "Value", "Amount", "Sum")
_RATE_TAGS = ("Rate", "Percent", "VatRate")


@dataclass(frozen=True)
class SummaryNode:
    node_id: str
    parent_id: str | None
    tag: str
    label: str
    kind: str
    base_value: dict[str, Any]
    current_value: dict[str, Any]
    rate: str | None
    children: tuple[SummaryNode, ...]
    address: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "parent_id": self.parent_id,
            "tag": self.tag,
            "label": self.label,
            "kind": self.kind,
            "base_value": dict(self.base_value),
            "current_value": dict(self.current_value),
            "rate": self.rate,
            "children": [c.to_dict() for c in self.children],
            "address": dict(self.address),
        }


@dataclass(frozen=True)
class SummaryTree:
    root_nodes: tuple[SummaryNode, ...]
    total_base: dict[str, Any]
    total_current: dict[str, Any]
    vat: dict[str, Any]
    grand_total: dict[str, Any]

    def flatten_totals(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []

        def _walk(node: SummaryNode) -> None:
            curr = node.current_value
            amt = curr.get("value") if curr.get("state") in ("present", "zero") else None
            out.append(
                {
                    "node_id": node.node_id,
                    "parent_id": node.parent_id,
                    "source_node_id": node.node_id,
                    "source_parent_node_id": node.parent_id,
                    "section_id": None,
                    "position": len(out) + 1,
                    "label": node.label,
                    "kind": node.kind,
                    "amount": amt,
                    "rate": node.rate,
                    "chapter_number": None,
                    "page": 1,
                    "source_location": node.address["selector"]["path"][0],
                    "address": dict(node.address),
                    "attributes": {"tag": node.tag, "base_value": dict(node.base_value)},
                }
            )
            for ch in node.children:
                _walk(ch)

        for root in self.root_nodes:
            _walk(root)
        return out

    def to_dict(self) -> dict[str, Any]:
        return {
            "root_nodes": [n.to_dict() for n in self.root_nodes],
            "total_base": dict(self.total_base),
            "total_current": dict(self.total_current),
            "vat": dict(self.vat),
            "grand_total": dict(self.grand_total),
            "totals": self.flatten_totals(),
        }


def _direct_value(elem: ET.Element, tags: tuple[str, ...]) -> str | None:
    tag_set = set(tags)
    for child in elem:
        if local_tag(child.tag) in tag_set:
            return "" if child.text is None else child.text
    for key in tags:
        if key in elem.attrib:
            return elem.attrib[key]
    return None


def _is_summary_leaf_or_group(elem: ET.Element) -> bool:
    tag = local_tag(elem.tag)
    if tag in _SUMMARY_CONTAINERS or tag in _SUMMARY_KIND_BY_TAG:
        return True
    return tag in ("SummaryItem", "TotalLine", "CostLine", "Ending")


def build_gge_summary_tree(
    root: ET.Element,
    *,
    root_name: str,
    part: str = "gge",
    snap: str = "offline",
) -> SummaryTree:
    """Recursively extract SummaryTree from a GGE XML document root."""
    counter = 0

    def _build_node(elem: ET.Element, parent_id: str | None, xpath: str) -> SummaryNode:
        nonlocal counter
        counter += 1
        node_id = f"sum_{counter}"
        tag = local_tag(elem.tag)
        kind = _SUMMARY_KIND_BY_TAG.get(tag, elem.attrib.get("kind") or "other")
        label = (_direct_value(elem, _LABEL_TAGS) or elem.attrib.get("Name") or tag).strip()
        raw_base = _direct_value(elem, _BASE_VALUE_TAGS)
        raw_curr = _direct_value(elem, _CURR_VALUE_TAGS)
        if raw_curr is None and len(elem) == 0 and elem.text is not None:
            raw_curr = elem.text
        base_dec = parse_four_state_decimal(raw_base).to_dict()
        curr_dec = parse_four_state_decimal(raw_curr).to_dict()
        rate = _direct_value(elem, _RATE_TAGS)
        children: list[SummaryNode] = []
        child_counts: dict[str, int] = {}
        for child in elem:
            ctag = local_tag(child.tag)
            if not _is_summary_leaf_or_group(child):
                continue
            child_counts[ctag] = child_counts.get(ctag, 0) + 1
            children.append(_build_node(child, node_id, f"{xpath}/{ctag}[{child_counts[ctag]}]"))
        return SummaryNode(
            node_id=node_id,
            parent_id=parent_id,
            tag=tag,
            label=label,
            kind=kind,
            base_value=base_dec,
            current_value=curr_dec,
            rate=rate.strip() if isinstance(rate, str) and rate.strip() else None,
            children=tuple(children),
            address=make_address(part=part, ref=node_id, path=xpath, snap=snap),
        )

    roots: list[SummaryNode] = []
    seen_tags: dict[str, int] = {}
    for child in root:
        ctag = local_tag(child.tag)
        if ctag in _SUMMARY_CONTAINERS:
            seen_tags[ctag] = seen_tags.get(ctag, 0) + 1
            roots.append(_build_node(child, None, f"/{root_name}[1]/{ctag}[{seen_tags[ctag]}]"))

    absent = {"state": "absent"}
    total_base = absent
    total_current = absent
    vat = absent
    grand_total = absent

    def _scan(node: SummaryNode) -> None:
        nonlocal total_base, total_current, vat, grand_total
        if node.kind == "vat" and vat["state"] == "absent" and node.current_value["state"] != "absent":
            vat = node.current_value
        if node.kind == "grand_total" and node.current_value["state"] != "absent":
            grand_total = node.current_value
        if node.kind == "subtotal_no_vat" and node.current_value["state"] != "absent":
            total_current = node.current_value
        if node.base_value["state"] != "absent" and node.kind in ("grand_total", "subtotal_no_vat"):
            total_base = node.base_value
        for ch in node.children:
            _scan(ch)

    for r in roots:
        _scan(r)

    return SummaryTree(
        root_nodes=tuple(roots),
        total_base=total_base,
        total_current=total_current,
        vat=vat,
        grand_total=grand_total,
    )
