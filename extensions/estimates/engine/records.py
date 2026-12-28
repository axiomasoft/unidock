"""Record builders for estimate sections, subtotals, totals, resources, and items."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from extensions.estimates.engine.classify import (
    detect_calc_method,
    detect_estimate_type,
    detect_section_level,
    extract_after_symbol,
    extract_section_number,
    extract_tax_rate,
    is_child_total_label,
    norm_text,
)
from extensions.estimates.engine.row_builders import record_item_row, record_resource_row

__all__ = [
    "new_estimate",
    "record_item_row",
    "record_resource_row",
    "record_returnable_row",
    "record_section_header",
    "record_subtotal",
    "record_summary_row",
]


def new_estimate(
    weights: Mapping[str, Any],
    ordinal: int,
    title: str,
    page: int,
    address: dict[str, Any] | None,
    conf: float,
    *,
    source_sheet_name: str | None = None,
) -> dict[str, Any]:
    est_type = detect_estimate_type(weights, title) if title else None
    est_num = extract_after_symbol(title, "№") if title else None
    passport: dict[str, Any] = {"unit_scale_rub": 1}
    if est_type is not None:
        passport["type"] = est_type
    if est_num is not None:
        passport["estimate_number"] = est_num
    return {
        "estimate_id": f"est_{ordinal}",
        "ordinal": ordinal,
        "estimate_number": est_num,
        "title": title,
        "currency": "RUB",
        "base_year": None,
        "price_level": None,
        "regulatory_base": None,
        "calc_method": detect_calc_method(weights, title) if title else None,
        "tax_regime": None,
        "tax_rate": None,
        "total_amount": None,
        "labor_hours_workers": None,
        "labor_hours_machinists": None,
        "document_number": None,
        "document_date": None,
        "period_start": None,
        "period_end": None,
        "source_sheet_name": source_sheet_name,
        "source_row_start": None,
        "source_row_end": None,
        "source_page_start": page,
        "source_page_end": page,
        "start_page": page,
        "pages": [page],
        "rows_expected": None,
        "rows_extracted": 0,
        "detached_headers_linked": 0,
        "confidence": round(conf, 4),
        "source_address": address,
        "validation_status": "valid",
        "validation_notes": [],
        "passport": passport,
        "columns": [],
        "sections": [],
        "rows": [],
        "items": [],
        "totals": [],
        "work_types": [],
        "gaps": [],
        "stitch_report": None,
        "attributes": None,
    }


def record_returnable_row(
    est: dict[str, Any],
    label: str,
    total_dec: Decimal | None,
    logical_page: int,
    src_loc: str,
    address: dict[str, Any] | None,
    *,
    source_sheet_name: str | None = None,
) -> None:
    node_id = f"tot_{len(est['totals']) + 1}"
    sheet = source_sheet_name if source_sheet_name is not None else est.get("source_sheet_name")
    est["totals"].append(
        {
            "node_id": node_id,
            "parent_id": None,
            "source_node_id": node_id,
            "source_parent_node_id": None,
            "section_id": None,
            "position": len(est["totals"]) + 1,
            "label": label,
            "kind": "returnable_informational",
            "amount": str(total_dec) if total_dec is not None else None,
            "rate": None,
            "chapter_number": None,
            "page": logical_page,
            "source_location": src_loc,
            "source_sheet_name": sheet,
            "address": address,
        }
    )


def record_section_header(
    weights: Mapping[str, Any],
    est: dict[str, Any],
    sec_stack: list[tuple[str, str, int, str]],
    label: str,
    row_type: str,
    logical_page: int,
    r: int,
    src_loc: str,
    address: dict[str, Any] | None,
    *,
    source_sheet_name: str | None = None,
) -> None:
    sec_level = detect_section_level(weights, label) or ("subsection" if row_type == "subsection_header" else "section")
    if sec_level == "chapter":
        sec_stack.clear()
        depth = 1
    elif sec_level == "section":
        while sec_stack and sec_stack[-1][1] != "chapter":
            sec_stack.pop()
        depth = len(sec_stack) + 1
    else:
        while sec_stack and sec_stack[-1][1] == "subsection":
            sec_stack.pop()
        depth = len(sec_stack) + 1
    parent_sec_id = sec_stack[-1][0] if sec_stack else None
    sec_pos = len(est["sections"]) + 1
    sec_id = f"sec_{sec_pos}"
    heading_path = [entry[3] for entry in sec_stack] + [label]
    sheet = source_sheet_name if source_sheet_name is not None else est.get("source_sheet_name")
    est["sections"].append(
        {
            "section_id": sec_id,
            "parent_id": parent_sec_id,
            "position": sec_pos,
            "title": label,
            "number": extract_section_number(label),
            "depth": depth,
            "heading_path": heading_path,
            "start_row": len(est["rows"]),
            "end_row": None,
            "declared_subtotal": None,
            "computed_subtotal": None,
            "source_sheet_name": sheet,
            "address": address,
        }
    )
    sec_stack.append((sec_id, sec_level, depth, label))
    est["rows"].append(
        {
            "row_index": len(est["rows"]),
            "row_type": row_type,
            "section_id": sec_id,
            "section_title": label,
            "heading_path": heading_path,
            "name": label,
            "page": logical_page,
            "row": r,
            "source_location": src_loc,
            "source_sheet_name": sheet,
            "address": address,
        }
    )


def record_subtotal(
    weights: Mapping[str, Any],
    est: dict[str, Any],
    sec_stack: list[tuple[str, str, int, str]],
    label: str,
    total_raw: str,
    total_dec: Decimal,
    logical_page: int,
    r: int,
    src_loc: str,
    address: dict[str, Any] | None,
    *,
    source_sheet_name: str | None = None,
) -> None:
    active_sec_id = sec_stack[-1][0] if sec_stack else None
    active_sec_title = sec_stack[-1][3] if sec_stack else None
    active_heading_path = [entry[3] for entry in sec_stack]
    low_lbl = norm_text(label)
    row_type_tokens = weights.get("row_type_tokens") or {}
    levels = (
        ("subsection", "subsection_header"),
        ("chapter", "chapter_header"),
        ("section", "section_header"),
    )
    target_level = next(
        (lvl for lvl, key in levels if any(norm_text(t) in low_lbl for t in row_type_tokens.get(key, ()))),
        None,
    )
    target_sec_id: str | None = active_sec_id
    if target_level is not None:
        for entry in reversed(sec_stack):
            if entry[1] == target_level:
                target_sec_id = entry[0]
                break
    if target_sec_id is not None:
        for sec in reversed(est["sections"]):
            if sec["section_id"] == target_sec_id:
                sec["declared_subtotal"] = str(total_dec)
                sec["end_row"] = len(est["rows"])
                break
    sheet = source_sheet_name if source_sheet_name is not None else est.get("source_sheet_name")
    est["rows"].append(
        {
            "row_index": len(est["rows"]),
            "row_type": "subtotal",
            "section_id": target_sec_id,
            "section_title": active_sec_title,
            "heading_path": active_heading_path,
            "name": label,
            "total_price_curr": total_raw,
            "page": logical_page,
            "row": r,
            "source_location": src_loc,
            "source_sheet_name": sheet,
            "address": address,
        }
    )


def record_summary_row(
    weights: Mapping[str, Any],
    est: dict[str, Any],
    last_root_total: list[str | None],
    est_idx: int,
    label: str,
    total_raw: str,
    total_dec: Decimal | None,
    t_kind: str | None,
    logical_page: int,
    r: int,
    src_loc: str,
    address: dict[str, Any] | None,
    *,
    source_sheet_name: str | None = None,
) -> None:
    resolved_kind = t_kind or "grand_total"
    node_id = f"tot_{len(est['totals']) + 1}"
    vat_rate = extract_tax_rate(weights, label, ()) if resolved_kind == "vat" else None
    if vat_rate is not None and est["tax_rate"] is None:
        est["tax_rate"] = vat_rate
        est["passport"]["vat_rate"] = vat_rate
    is_child = is_child_total_label(weights, label)
    parent_total_id = last_root_total[est_idx] if is_child else None
    if not is_child:
        last_root_total[est_idx] = node_id
    sheet = source_sheet_name if source_sheet_name is not None else est.get("source_sheet_name")
    est["totals"].append(
        {
            "node_id": node_id,
            "parent_id": parent_total_id,
            "source_node_id": node_id,
            "source_parent_node_id": parent_total_id,
            "section_id": None,
            "position": len(est["totals"]) + 1,
            "label": label,
            "kind": resolved_kind,
            "amount": str(total_dec) if total_dec is not None else None,
            "rate": vat_rate,
            "chapter_number": None,
            "page": logical_page,
            "source_location": src_loc,
            "source_sheet_name": sheet,
            "address": address,
        }
    )
    if resolved_kind == "grand_total" and total_dec is not None:
        est["total_amount"] = str(total_dec.quantize(Decimal("0.01")))
    est["rows"].append(
        {
            "row_index": len(est["rows"]),
            "row_type": "summary_row",
            "section_id": None,
            "section_title": None,
            "heading_path": [],
            "name": label,
            "total_price_curr": total_raw,
            "page": logical_page,
            "row": r,
            "source_location": src_loc,
            "source_sheet_name": sheet,
            "address": address,
        }
    )
