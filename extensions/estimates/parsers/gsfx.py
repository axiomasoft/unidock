"""Domain GSFX parser migrated out of Rust core (`crates/readers/src/office/gsfx.rs`)."""

from __future__ import annotations

import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from io import BytesIO
from typing import Any

from extensions.estimates.parsers.gsfx_mapper import (
    MAX_GSFX_MEMBER_BYTES,
    collect_attachments_recursive,
    collect_cost_nodes,
    map_catalog_entries,
    map_position_resources,
)
from extensions.estimates.parsers.xml_common import (
    decode_legacy_text,
    local_tag,
    make_address,
    parse_four_state_decimal,
    safe_parse_xml,
)

GSFX_DOC_TYPE_GUID = "{2B0470FD-477C-4359-9F34-EEBE36B7D340}"


@dataclass(frozen=True)
class ParsedGsfx:
    properties: dict[str, str]
    positions: tuple[dict[str, Any], ...]
    catalog: tuple[dict[str, Any], ...]
    gaps: tuple[dict[str, Any], ...]
    chapters: tuple[dict[str, Any], ...] = ()
    totals: tuple[dict[str, Any], ...] = ()
    attachments: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "properties": self.properties,
            "positions": list(self.positions),
            "catalog": list(self.catalog),
            "chapters": list(self.chapters),
            "totals": list(self.totals),
            "attachments": list(self.attachments),
            "gaps": list(self.gaps),
        }


def _parse_properties(raw: bytes) -> dict[str, str]:
    text, _ = decode_legacy_text(raw)
    props: dict[str, str] = {}
    for line in text.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            props[k.strip()] = v.strip()
    return props


def _walk_chapters(
    container: ET.Element,
    *,
    parent_id: str | None,
    depth: int,
    part: str,
    snap: str,
    chapters: list[dict[str, Any]],
    positions: list[dict[str, Any]],
) -> None:
    for node in container:
        ntag = local_tag(node.tag)
        if ntag in ("Chapter", "SubChapter", "Section"):
            sec_idx = len(chapters) + 1
            chap_id = f"sec_{sec_idx}"
            ch_attrs = dict(node.attrib)
            caption = str(ch_attrs.get("Caption") or ch_attrs.get("Name") or ntag)
            ch_path = f"/Document[1]/Chapters[1]/{ntag}[{sec_idx}]"
            chapters.append(
                {
                    "section_id": chap_id,
                    "parent_id": parent_id,
                    "position": sec_idx,
                    "title": caption,
                    "number": ch_attrs.get("Code") or ch_attrs.get("Number"),
                    "depth": depth,
                    "heading_path": [caption],
                    "start_row": len(positions),
                    "end_row": None,
                    "declared_subtotal": None,
                    "computed_subtotal": None,
                    "address": make_address(part=part, ref=chap_id, path=ch_path, snap=snap),
                    "attributes": ch_attrs,
                }
            )
            _walk_chapters(
                node,
                parent_id=chap_id,
                depth=depth + 1,
                part=part,
                snap=snap,
                chapters=chapters,
                positions=positions,
            )
            chapters[sec_idx - 1]["end_row"] = len(positions)
        elif ntag == "Position":
            pos_idx = len(positions) + 1
            pos_path = f"/Document[1]/Chapters[1]/Chapter[1]/Position[{pos_idx}]"
            quantities = [
                {
                    "value": parse_four_state_decimal(sub.attrib.get("Result")).to_dict(),
                    "attributes": dict(sub.attrib),
                    "address": make_address(
                        part=part, ref=f"qty{pos_idx}_{q_idx}", path=f"{pos_path}/Quantity[{q_idx}]", snap=snap
                    ),
                }
                for q_idx, sub in enumerate(node, start=1)
                if local_tag(sub.tag) == "Quantity"
            ]
            resources, coeffs, idxs, tzm, itog = map_position_resources(node, pos_path, part, snap)
            pattrs = dict(node.attrib)
            positions.append(
                {
                    "row": pos_idx,
                    "chapter_id": parent_id,
                    "position_number": pattrs.get("Number") or str(pos_idx),
                    "code": pattrs.get("Code"),
                    "name": str(pattrs.get("Caption") or pattrs.get("Name") or ""),
                    "unit": pattrs.get("Units") or pattrs.get("Unit"),
                    "attributes": pattrs,
                    "chapter_attributes": dict(container.attrib),
                    "quantities": quantities,
                    "resources": resources,
                    "coefficients": coeffs,
                    "indexes": idxs,
                    "tzm_2022": tzm,
                    "itog": itog,
                    "cost_nodes": collect_cost_nodes(node, pos_path, part, snap),
                    "address": make_address(part=part, ref=f"row{pos_idx}", path=pos_path, snap=snap),
                }
            )


def _append_property_total_fallback(
    totals: list[dict[str, Any]],
    props: dict[str, str],
    *,
    part: str,
    snap: str,
) -> None:
    if any(t.get("amount") is not None for t in totals):
        return
    prop_total = parse_four_state_decimal(props.get("Total"))
    if prop_total.state in ("present", "zero"):
        t_idx = len(totals) + 1
        totals.append(
            {
                "node_id": f"tot_{t_idx}",
                "parent_id": None,
                "position": t_idx,
                "label": "Total",
                "kind": "grand_total",
                "amount": prop_total.to_dict().get("value"),
                "address": make_address(part=part, ref="prop_total", path="/Properties.txt/Total", snap=snap),
            }
        )


def parse_gsfx_bytes(raw: bytes, *, part: str = "gsfx", snap: str = "offline") -> ParsedGsfx:
    """Parse a GSFX ZIP container (`Data.xml`, `Properties.txt`, and recursive attachments).

    Encrypted containers return `gap = "gsfx_encrypted_container"` without throwing.
    """
    gaps: list[dict[str, Any]] = []
    with zipfile.ZipFile(BytesIO(raw)) as zf:
        infos = zf.infolist()
        if any((info.flag_bits & 0x1) != 0 for info in infos):
            gaps.append(
                {
                    "reason": "gsfx_encrypted_container",
                    "detail": "ZIP entry has encryption flag set.",
                    "address": make_address(part=part, ref="archive", path="/", snap=snap),
                }
            )
            return ParsedGsfx(properties={}, positions=(), catalog=(), gaps=tuple(gaps))

        names = {info.filename: info for info in infos}
        props: dict[str, str] = {}
        if "Properties.txt" in names and names["Properties.txt"].file_size <= MAX_GSFX_MEMBER_BYTES:
            props = _parse_properties(zf.read("Properties.txt"))
        if "Data.xml" not in names:
            gaps.append(
                {
                    "reason": "gsfx_missing_data_xml",
                    "detail": "Data.xml missing from GSFX container.",
                    "address": make_address(part=part, ref="archive", path="/", snap=snap),
                }
            )
            attachments = collect_attachments_recursive(raw, part=part, snap=snap, gaps=gaps)
            return ParsedGsfx(
                properties=props, positions=(), catalog=(), gaps=tuple(gaps), attachments=tuple(attachments)
            )
        data_info = names["Data.xml"]
        if data_info.file_size > MAX_GSFX_MEMBER_BYTES:
            raise ValueError("gsfx_data_xml_limit")
        xml_bytes = zf.read("Data.xml")

    attachments = collect_attachments_recursive(raw, part=part, snap=snap, gaps=gaps)
    root = safe_parse_xml(xml_bytes)
    doc_type = root.attrib.get("DocumentType")
    if doc_type != GSFX_DOC_TYPE_GUID:
        gaps.append(
            {
                "reason": "gsfx_unexpected_document_type",
                "detail": f"DocumentType={doc_type!r}",
                "address": make_address(part=part, ref="root", path="/Document[1]", snap=snap),
            }
        )

    chapters: list[dict[str, Any]] = []
    positions: list[dict[str, Any]] = []
    catalog: list[dict[str, Any]] = []
    totals: list[dict[str, Any]] = []
    for child in root:
        ctag = local_tag(child.tag)
        if ctag == "Chapters":
            _walk_chapters(child, parent_id=None, depth=1, part=part, snap=snap, chapters=chapters, positions=positions)
        elif ctag in ("Indexes", "Koefficients"):
            catalog.extend(map_catalog_entries(child, ctag, part, snap, len(catalog)))
        elif ctag in ("Itog", "Totals"):
            t_idx = len(totals) + 1
            t_val = parse_four_state_decimal(child.attrib.get("TotalCurr") or child.attrib.get("Value"))
            totals.append(
                {
                    "node_id": f"tot_{t_idx}",
                    "parent_id": None,
                    "position": t_idx,
                    "label": str(child.attrib.get("Caption") or ctag),
                    "kind": "grand_total",
                    "amount": t_val.to_dict().get("value"),
                    "address": make_address(
                        part=part, ref=f"tot{t_idx}", path=f"/Document[1]/{ctag}[{t_idx}]", snap=snap
                    ),
                }
            )

    _append_property_total_fallback(totals, props, part=part, snap=snap)

    return ParsedGsfx(
        properties=props,
        positions=tuple(positions),
        catalog=tuple(catalog),
        gaps=tuple(gaps),
        chapters=tuple(chapters),
        totals=tuple(totals),
        attachments=tuple(attachments),
    )
