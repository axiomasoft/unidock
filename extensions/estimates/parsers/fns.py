"""FNS XML parser for КС-2 1.00, КС-3 1.00 (Order No. ED-7-26/691@), and УПД 5.03."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Any

from extensions.estimates.parsers.xml_common import (
    local_tag,
    make_address,
    parse_four_state_decimal,
    safe_parse_xml,
)


@dataclass(frozen=True)
class ParsedFnsDocument:
    profile: str
    form_version: str
    knd: str | None
    document_number: str | None
    document_date: str | None
    rows: tuple[dict[str, Any], ...]
    gaps: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "profile": self.profile,
            "form_version": self.form_version,
            "knd": self.knd,
            "document_number": self.document_number,
            "document_date": self.document_date,
            "rows": list(self.rows),
            "gaps": list(self.gaps),
        }


def _detect_profile(root: ET.Element, form_ver: str, knd: str | None) -> str:
    if form_ver == "5.03" or knd == "1115131":
        return "fns_upd_5_03"
    if knd == "1175001" or _has_tag(root, "АктВыпРаб"):
        return "fns_ks2_1_00"
    if knd == "1175002" or _has_tag(root, "СправкаСтоимРаб"):
        return "fns_ks3_1_00"
    return "fns_unknown"


def _has_tag(root: ET.Element, target: str) -> bool:
    return any(local_tag(el.tag) == target for el in root.iter())


def parse_fns_xml(
    raw: bytes | str,
    *,
    part: str = "fns",
    snap: str = "offline",
) -> ParsedFnsDocument:
    """Parse FNS КС-2 1.00, КС-3 1.00, and УПД 5.03 using exact Decimal and zero regex."""
    root = safe_parse_xml(raw)
    form_ver = root.attrib.get("ВерсФорм", "").strip()
    knd: str | None = None
    doc_num: str | None = None
    doc_date: str | None = None
    gaps: list[dict[str, Any]] = []
    rows: list[dict[str, Any]] = []

    for elem in root.iter():
        tag = local_tag(elem.tag)
        if tag == "Документ" and knd is None:
            knd = elem.attrib.get("КНД")
        elif tag in ("СвСчФакт", "СвДок", "РеквДок") and doc_num is None:
            doc_num = elem.attrib.get("НомерДок") or elem.attrib.get("НомерСчФ")
            doc_date = elem.attrib.get("ДатаДок") or elem.attrib.get("ДатаСчФ")

    profile = _detect_profile(root, form_ver, knd)
    if profile == "fns_unknown":
        gaps.append(
            {
                "reason": "fns_unrecognized_profile",
                "detail": f"form_ver={form_ver!r}, knd={knd!r}",
                "address": make_address(part=part, ref="root", path="/Файл[1]", snap=snap),
            }
        )

    idx = 0
    for elem in root.iter():
        tag = local_tag(elem.tag)
        if tag not in ("СведТов", "СведРаб", "СтрКС3"):
            continue
        idx += 1
        name = elem.attrib.get("НаимТов") or elem.attrib.get("НаимРаб") or elem.attrib.get("Наим")
        qty = parse_four_state_decimal(elem.attrib.get("КолТов") or elem.attrib.get("КолВо"))
        price = parse_four_state_decimal(elem.attrib.get("ЦенаТов") or elem.attrib.get("Цена"))
        net = parse_four_state_decimal(elem.attrib.get("СтТовБезНДС") or elem.attrib.get("СтБезНДС"))
        total = parse_four_state_decimal(elem.attrib.get("СтТовУчНал") or elem.attrib.get("СтВсего"))
        unit_code = elem.attrib.get("ОКЕИ_Тов") or elem.attrib.get("ОКЕИ")
        rows.append(
            {
                "row": idx,
                "name": name,
                "unit_code": unit_code,
                "quantity": qty.to_dict(),
                "price": price.to_dict(),
                "amount_no_tax": net.to_dict(),
                "total": total.to_dict(),
                "address": make_address(
                    part=part,
                    ref=f"row{idx}",
                    path=f"/Файл[1]/{tag}[{idx}]",
                    snap=snap,
                ),
            }
        )

    return ParsedFnsDocument(
        profile=profile,
        form_version=form_ver,
        knd=knd,
        document_number=doc_num,
        document_date=doc_date,
        rows=tuple(rows),
        gaps=tuple(gaps),
    )
