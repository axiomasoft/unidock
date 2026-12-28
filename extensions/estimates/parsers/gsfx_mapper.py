"""Structured mappers and recursive attachment inventory for GSFX containers (zero regex)."""

from __future__ import annotations

import hashlib
import xml.etree.ElementTree as ET
import zipfile
from io import BytesIO
from pathlib import PurePosixPath
from typing import Any

from extensions.estimates.parsers.xml_common import (
    local_tag,
    make_address,
    parse_four_state_decimal,
)

MAX_GSFX_MEMBER_BYTES = 4 << 20
MAX_ATTACHMENT_DEPTH = 4
MAX_ATTACHMENTS = 256
CONTAINER_EXTENSIONS = frozenset({".zip", ".gsfx"})
SELECTED_COST_NODES = frozenset({"PriceBase", "PriceCurr", "Total", "ExcludedKfs", "K", "Tzm2022", "Itog"})
_RESOURCE_TYPE_BY_TAG = {
    "Tzr": "labor",
    "Tzm": "labor",
    "Tzm2022": "labor",
    "Mat": "material",
    "Material": "material",
    "Mch": "machine",
    "Machine": "machine",
    "Equip": "equipment",
    "Equipment": "equipment",
}


def _classify_attachment(ext: str) -> str:
    if ext in CONTAINER_EXTENSIONS:
        return "nested_container"
    if ext in (".xml", ".gge", ".mge"):
        return "xml_payload"
    if ext in (".sig", ".sign", ".p7s"):
        return "signature"
    if ext in (".txt", ".ini", ".cfg"):
        return "metadata"
    return "attachment"


def collect_attachments_recursive(
    raw: bytes,
    *,
    part: str,
    snap: str,
    gaps: list[dict[str, Any]],
    parent_path: str = "",
    depth: int = 0,
    counter: list[int] | None = None,
) -> list[dict[str, Any]]:
    """Recursively inventory container members and nested ZIP/GSFX archives safely."""
    out: list[dict[str, Any]] = []
    seen = counter if counter is not None else [0]
    if depth > MAX_ATTACHMENT_DEPTH:
        gaps.append(
            {
                "reason": "gsfx_attachment_depth_exceeded",
                "detail": f"Exceeded max depth {MAX_ATTACHMENT_DEPTH} at {parent_path}",
                "address": make_address(part=part, ref="archive", path=parent_path or "/", snap=snap),
            }
        )
        return out
    with zipfile.ZipFile(BytesIO(raw)) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            if seen[0] >= MAX_ATTACHMENTS:
                gaps.append(
                    {
                        "reason": "gsfx_attachment_limit_exceeded",
                        "detail": f"Exceeded max attachments {MAX_ATTACHMENTS}",
                        "address": make_address(part=part, ref="archive", path=parent_path or "/", snap=snap),
                    }
                )
                break
            seen[0] += 1
            entry_path = f"{parent_path}!/{info.filename}" if parent_path else info.filename
            name = PurePosixPath(info.filename).name
            ext = PurePosixPath(name).suffix.lower()
            encrypted = bool(info.flag_bits & 0x1)
            is_container = ext in CONTAINER_EXTENSIONS
            digest: str | None = None
            nested_bytes: bytes | None = None
            if not encrypted and info.file_size <= MAX_GSFX_MEMBER_BYTES:
                blob = zf.read(info.filename)
                digest = hashlib.sha256(blob).hexdigest()
                if is_container:
                    nested_bytes = blob
            elif encrypted and depth > 0:
                gaps.append(
                    {
                        "reason": "gsfx_encrypted_attachment",
                        "detail": f"Encrypted nested entry: {entry_path}",
                        "address": make_address(part=part, ref=f"att{seen[0]}", path=f"/{entry_path}", snap=snap),
                    }
                )
            out.append(
                {
                    "entry_path": entry_path,
                    "parent_archive_path": parent_path or "/",
                    "depth": depth,
                    "name": name,
                    "extension": ext,
                    "size_bytes": info.file_size,
                    "sha256": digest,
                    "is_container": is_container,
                    "encrypted": encrypted,
                    "kind": _classify_attachment(ext),
                    "address": make_address(part=part, ref=f"att{seen[0]}", path=f"/{entry_path}", snap=snap),
                }
            )
            if nested_bytes is not None:
                try:
                    out.extend(
                        collect_attachments_recursive(
                            nested_bytes,
                            part=part,
                            snap=snap,
                            gaps=gaps,
                            parent_path=entry_path,
                            depth=depth + 1,
                            counter=seen,
                        )
                    )
                except zipfile.BadZipFile:
                    gaps.append(
                        {
                            "reason": "gsfx_corrupt_nested_archive",
                            "detail": f"Invalid nested archive: {entry_path}",
                            "address": make_address(part=part, ref=f"att{seen[0]}", path=f"/{entry_path}", snap=snap),
                        }
                    )
    return out


def collect_cost_nodes(pos_el: ET.Element, pos_path: str, part: str, snap: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for child in pos_el.iter():
        if child is pos_el:
            continue
        tag = local_tag(child.tag)
        if tag in SELECTED_COST_NODES:
            out.append(
                {
                    "tag": tag,
                    "attributes": dict(child.attrib),
                    "address": make_address(part=part, ref=tag, path=f"{pos_path}/{tag}", snap=snap),
                }
            )
    return out


def map_position_resources(
    pos_el: ET.Element, pos_path: str, part: str, snap: str
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Extract resources, coefficients, indexes, TZM-2022 entries, and Itog summary from a Position."""
    resources: list[dict[str, Any]] = []
    coefficients: list[dict[str, Any]] = []
    indexes: list[dict[str, Any]] = []
    tzm_2022: list[dict[str, Any]] = []
    itog: dict[str, Any] = {}
    res_idx = 0
    for child in pos_el.iter():
        if child is pos_el:
            continue
        tag = local_tag(child.tag)
        if tag in _RESOURCE_TYPE_BY_TAG or tag == "Resource":
            res_idx += 1
            qty = parse_four_state_decimal(child.attrib.get("Quantity") or child.attrib.get("Qty"))
            price = parse_four_state_decimal(child.attrib.get("Price") or child.attrib.get("PriceCurr"))
            p_base = parse_four_state_decimal(child.attrib.get("PriceBase"))
            total = parse_four_state_decimal(child.attrib.get("TotalCurr") or child.attrib.get("Total"))
            rec = {
                "resource_type": _RESOURCE_TYPE_BY_TAG.get(tag, "other"),
                "is_deductible": False,
                "code": child.attrib.get("Code"),
                "name": str(child.attrib.get("Caption") or child.attrib.get("Name") or tag),
                "unit": child.attrib.get("Unit"),
                "quantity": qty.to_dict().get("value"),
                "price_base": p_base.to_dict().get("value"),
                "price_curr": price.to_dict().get("value"),
                "total_curr": total.to_dict().get("value"),
                "source_location": f"{pos_path}/{tag}[{res_idx}]",
                "address": make_address(part=part, ref=f"res{res_idx}", path=f"{pos_path}/{tag}[{res_idx}]", snap=snap),
                "attributes": {"tag": tag, "raw_quantity": qty.to_dict(), "raw_price": price.to_dict()},
            }
            resources.append(rec)
            if tag == "Tzm2022":
                tzm_2022.append(
                    {
                        "quantity": qty.to_dict(),
                        "price": price.to_dict(),
                        "total": total.to_dict(),
                        "attributes": dict(child.attrib),
                        "address": rec["address"],
                    }
                )
        elif tag in ("K", "ExcludedKfs"):
            coefficients.append(
                {
                    "tag": tag,
                    "value": parse_four_state_decimal(child.attrib.get("Value")).to_dict(),
                    "attributes": dict(child.attrib),
                    "address": make_address(
                        part=part, ref=f"k{len(coefficients) + 1}", path=f"{pos_path}/{tag}", snap=snap
                    ),
                }
            )
        elif tag == "Index":
            indexes.append(
                {
                    "code": child.attrib.get("Code"),
                    "value": parse_four_state_decimal(child.attrib.get("Value")).to_dict(),
                    "attributes": dict(child.attrib),
                    "address": make_address(
                        part=part, ref=f"idx{len(indexes) + 1}", path=f"{pos_path}/Index", snap=snap
                    ),
                }
            )
        elif tag == "Itog" and child.attrib.get("DataType") == "Total":
            t_curr = parse_four_state_decimal(child.attrib.get("TotalCurr"))
            t_base = parse_four_state_decimal(child.attrib.get("TotalBase"))
            itog = {
                "total_curr": t_curr.to_dict(),
                "total_base": t_base.to_dict(),
                "attributes": dict(child.attrib),
            }
    return resources, coefficients, indexes, tzm_2022, itog


def map_catalog_entries(child: ET.Element, ctag: str, part: str, snap: str, start_idx: int) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    idx = start_idx
    for entry in child.iter():
        etag = local_tag(entry.tag)
        if etag not in ("Index", "K", "Overhead", "Profit"):
            continue
        idx += 1
        out.append(
            {
                "tag": etag,
                "catalog_kind": ctag.lower(),
                "value": parse_four_state_decimal(entry.attrib.get("Value")).to_dict(),
                "attributes": dict(entry.attrib),
                "address": make_address(
                    part=part, ref=f"cat{idx}", path=f"/Document[1]/{ctag}[1]/{etag}[{idx}]", snap=snap
                ),
            }
        )
    return out
