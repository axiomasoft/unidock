"""Domain GSFX parser migrated out of Rust core (`crates/readers/src/office/gsfx.rs`)."""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
from typing import Any
import xml.etree.ElementTree as ET
import zipfile

from extensions.estimates.parsers.xml_common import (
    decode_legacy_text,
    local_tag,
    make_address,
    parse_four_state_decimal,
    safe_parse_xml,
)

GSFX_DOC_TYPE_GUID = "{2B0470FD-477C-4359-9F34-EEBE36B7D340}"
_MAX_MEMBER_BYTES = 4 << 20
_SELECTED_NODES = {
    "PriceBase",
    "PriceCurr",
    "Total",
    "ExcludedKfs",
    "K",
    "Tzm2022",
    "Itog",
}


@dataclass(frozen=True)
class ParsedGsfx:
    properties: dict[str, str]
    positions: tuple[dict[str, Any], ...]
    catalog: tuple[dict[str, Any], ...]
    gaps: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "properties": self.properties,
            "positions": list(self.positions),
            "catalog": list(self.catalog),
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


def _collect_cost_nodes(pos_el: ET.Element, pos_path: str, part: str, snap: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for child in pos_el.iter():
        if child is pos_el:
            continue
        tag = local_tag(child.tag)
        if tag in _SELECTED_NODES:
            out.append({
                "tag": tag,
                "attributes": dict(child.attrib),
                "address": make_address(part=part, ref=tag, path=f"{pos_path}/{tag}", snap=snap),
            })
    return out


def parse_gsfx_bytes(raw: bytes, *, part: str = "gsfx", snap: str = "offline") -> ParsedGsfx:
    """Parse a GSFX ZIP container (`Data.xml` + `Properties.txt`).

    Encrypted containers return `gap = "gsfx_encrypted_container"` without throwing.
    """
    gaps: list[dict[str, Any]] = []
    with zipfile.ZipFile(BytesIO(raw)) as zf:
        infos = zf.infolist()
        if any((info.flag_bits & 0x1) != 0 for info in infos):
            gaps.append({
                "reason": "gsfx_encrypted_container",
                "detail": "ZIP entry has encryption flag set.",
                "address": make_address(part=part, ref="archive", path="/", snap=snap),
            })
            return ParsedGsfx(properties={}, positions=(), catalog=(), gaps=tuple(gaps))

        names = {info.filename: info for info in infos}
        props: dict[str, str] = {}
        if "Properties.txt" in names and names["Properties.txt"].file_size <= _MAX_MEMBER_BYTES:
            props = _parse_properties(zf.read("Properties.txt"))
        if "Data.xml" not in names:
            gaps.append({
                "reason": "gsfx_missing_data_xml",
                "detail": "Data.xml missing from GSFX container.",
                "address": make_address(part=part, ref="archive", path="/", snap=snap),
            })
            return ParsedGsfx(properties=props, positions=(), catalog=(), gaps=tuple(gaps))
        data_info = names["Data.xml"]
        if data_info.file_size > _MAX_MEMBER_BYTES:
            raise ValueError("gsfx_data_xml_limit")
        xml_bytes = zf.read("Data.xml")

    root = safe_parse_xml(xml_bytes)
    doc_type = root.attrib.get("DocumentType")
    if doc_type != GSFX_DOC_TYPE_GUID:
        gaps.append({
            "reason": "gsfx_unexpected_document_type",
            "detail": f"DocumentType={doc_type!r}",
            "address": make_address(part=part, ref="root", path="/Document[1]", snap=snap),
        })

    positions: list[dict[str, Any]] = []
    catalog: list[dict[str, Any]] = []
    pos_idx = 0
    for child in root:
        ctag = local_tag(child.tag)
        if ctag == "Chapters":
            for ch in child:
                if local_tag(ch.tag) != "Chapter":
                    continue
                ch_attrs = dict(ch.attrib)
                for pos in ch:
                    if local_tag(pos.tag) != "Position":
                        continue
                    pos_idx += 1
                    pos_path = f"/Document[1]/Chapters[1]/Chapter[1]/Position[{pos_idx}]"
                    quantities = []
                    for q_idx, sub in enumerate(pos, start=1):
                        if local_tag(sub.tag) == "Quantity":
                            quantities.append({
                                "value": parse_four_state_decimal(sub.attrib.get("Result")).to_dict(),
                                "attributes": dict(sub.attrib),
                                "address": make_address(
                                    part=part,
                                    ref=f"qty{pos_idx}_{q_idx}",
                                    path=f"{pos_path}/Quantity[{q_idx}]",
                                    snap=snap,
                                ),
                            })
                    positions.append({
                        "row": pos_idx,
                        "attributes": dict(pos.attrib),
                        "chapter_attributes": ch_attrs,
                        "quantities": quantities,
                        "cost_nodes": _collect_cost_nodes(pos, pos_path, part, snap),
                        "address": make_address(
                            part=part,
                            ref=f"row{pos_idx}",
                            path=pos_path,
                            snap=snap,
                        ),
                    })
        elif ctag in ("Indexes", "Koefficients"):
            for entry in child.iter():
                etag = local_tag(entry.tag)
                if etag in ("Index", "K"):
                    catalog.append({
                        "tag": etag,
                        "attributes": dict(entry.attrib),
                        "address": make_address(
                            part=part,
                            ref=f"cat{len(catalog) + 1}",
                            path=f"/Document[1]/{ctag}[1]/{etag}[{len(catalog) + 1}]",
                            snap=snap,
                        ),
                    })

    return ParsedGsfx(
        properties=props,
        positions=tuple(positions),
        catalog=tuple(catalog),
        gaps=tuple(gaps),
    )
