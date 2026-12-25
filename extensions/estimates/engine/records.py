"""Record builders for estimate sections, subtotals, totals, resources, and items."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from adapters.extensions.structural import parse_decimal_exact
from extensions.estimates.engine.classify import (
    classify_resource_type,
    detect_calc_method,
    detect_estimate_type,
    detect_section_level,
    extract_after_symbol,
    extract_section_number,
    extract_tax_rate,
    is_child_total_label,
    is_deductible_label,
    norm_text,
)
from extensions.estimates.engine.columns import (
    COST_BREAKDOWN_ROLES,
    KS3_ROLE_MAP,
    NR_SP_ROLE_MAP,
)
from extensions.estimates.normalization.units import normalize_unit


_STATE_ROLES = ("pos", "code", "name", "unit", "qty", "price_base", "price", "total_base", "total")


def _extract_field_and_state(
    row_cells: Mapping[int, str],
    header_map_rev: Mapping[str, int],
    role: str,
) -> tuple[str | None, str]:
    col = header_map_rev.get(role)
    if col is None or col not in row_cells:
        return None, "absent"
    raw = str(row_cells[col]).strip()
    if raw == "":
        return None, "empty"
    if role in ("qty", "price_base", "price", "total_base", "total"):
        parsed = parse_decimal_exact(raw)
        if parsed is not None and parsed == Decimal("0"):
            return raw, "zero"
    return raw, "present"


def new_estimate(
    weights: Mapping[str, Any],
    ordinal: int,
    title: str,
    page: int,
    address: dict[str, Any] | None,
    conf: float,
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
        "source_sheet_name": None,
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
) -> None:
    node_id = f"tot_{len(est['totals']) + 1}"
    est["totals"].append({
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
        "address": address,
    })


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
) -> None:
    sec_level = detect_section_level(weights, label) or (
        "subsection" if row_type == "subsection_header" else "section"
    )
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
    est["sections"].append({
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
        "address": address,
    })
    sec_stack.append((sec_id, sec_level, depth, label))
    est["rows"].append({
        "row_index": len(est["rows"]),
        "row_type": row_type,
        "section_id": sec_id,
        "section_title": label,
        "heading_path": heading_path,
        "name": label,
        "page": logical_page,
        "row": r,
        "source_location": src_loc,
        "address": address,
    })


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
        (
            lvl
            for lvl, key in levels
            if any(norm_text(t) in low_lbl for t in row_type_tokens.get(key, ()))
        ),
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
    est["rows"].append({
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
        "address": address,
    })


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
    est["totals"].append({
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
        "address": address,
    })
    if resolved_kind == "grand_total" and total_dec is not None:
        est["total_amount"] = str(total_dec.quantize(Decimal("0.01")))
    est["rows"].append({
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
        "address": address,
    })


def record_resource_row(
    weights: Mapping[str, Any],
    est: dict[str, Any],
    sec_stack: list[tuple[str, str, int, str]],
    label: str,
    mapped_vals: Mapping[str, str],
    total_dec: Decimal | None,
    unit_aliases: Mapping[str, Sequence[str]] | None,
    logical_page: int,
    r: int,
    src_loc: str,
    address: dict[str, Any] | None,
) -> None:
    raw_unit = mapped_vals.get("unit")
    u_base, u_mult, _ = normalize_unit(raw_unit, unit_aliases)
    res_rec: dict[str, Any] = {
        "resource_type": classify_resource_type(weights, f"{mapped_vals.get('code', '')} {label}"),
        "is_deductible": is_deductible_label(weights, label, total_dec),
        "code": mapped_vals.get("code"),
        "name": label,
        "unit": raw_unit,
        "unit_base": u_base,
        "unit_multiplier": str(u_mult),
        "quantity": mapped_vals.get("qty"),
        "price_base": mapped_vals.get("price_base"),
        "price_curr": mapped_vals.get("price"),
        "total_base": mapped_vals.get("total_base"),
        "total_curr": mapped_vals.get("total"),
        "index_code": mapped_vals.get("index_code"),
        "index_value": mapped_vals.get("index_value"),
        "transport_cost": None,
        "zsr_cost": None,
        "source_location": src_loc,
    }
    est["items"][-1].setdefault("resources", []).append(res_rec)
    est["rows"].append({
        "row_index": len(est["rows"]),
        "row_type": "resource_row",
        "section_id": sec_stack[-1][0] if sec_stack else None,
        "section_title": sec_stack[-1][3] if sec_stack else None,
        "heading_path": [entry[3] for entry in sec_stack],
        "code": mapped_vals.get("code"),
        "name": label,
        "unit": raw_unit,
        "quantity": mapped_vals.get("qty"),
        "unit_price_curr": mapped_vals.get("price"),
        "total_price_curr": mapped_vals.get("total"),
        "page": logical_page,
        "row": r,
        "source_location": src_loc,
        "address": address,
    })


def record_item_row(
    weights: Mapping[str, Any],
    est: dict[str, Any],
    sec_stack: list[tuple[str, str, int, str]],
    label: str,
    mapped_vals: Mapping[str, str],
    extra_cols: Mapping[str, str],
    total_dec: Decimal | None,
    unit_aliases: Mapping[str, Sequence[str]] | None,
    logical_page: int,
    r: int,
    src_loc: str,
    address: dict[str, Any] | None,
    *,
    row_cells: Mapping[int, str] | None = None,
    header_map: Mapping[int, str] | None = None,
) -> None:
    cell_states: dict[str, str] = {}
    if row_cells is not None and header_map is not None:
        header_map_rev = {role: col for col, role in header_map.items()}
        field_vals: dict[str, str | None] = {}
        for role in _STATE_ROLES:
            val, state = _extract_field_and_state(row_cells, header_map_rev, role)
            field_vals[role] = val
            cell_states[role] = state
    else:
        field_vals = {role: (mapped_vals.get(role) or None) for role in _STATE_ROLES}
        for role in _STATE_ROLES:
            raw = mapped_vals.get(role)
            if raw is None:
                cell_states[role] = "absent"
            elif raw.strip() == "":
                cell_states[role] = "empty"
            else:
                parsed = parse_decimal_exact(raw) if role in ("qty", "price_base", "price", "total_base", "total") else None
                cell_states[role] = "zero" if (parsed is not None and parsed == Decimal("0")) else "present"

    raw_unit = field_vals["unit"]
    unit_base, unit_mult, _ = normalize_unit(raw_unit, unit_aliases)
    is_ded = is_deductible_label(weights, label, total_dec)

    item_attrs: dict[str, Any] = {}
    cb_dict = {k: mapped_vals[k] for k in COST_BREAKDOWN_ROLES if k in mapped_vals}
    nr_sp_dict = {dst: mapped_vals[src] for src, dst in NR_SP_ROLE_MAP.items() if src in mapped_vals}
    ks3_dict = {dst: mapped_vals[src] for src, dst in KS3_ROLE_MAP.items() if src in mapped_vals}
    if cb_dict:
        item_attrs["cost_breakdown"] = cb_dict
    if nr_sp_dict:
        item_attrs["nr_sp"] = nr_sp_dict
    if ks3_dict:
        item_attrs["ks3_amounts"] = ks3_dict
    for src_key, dst_key in (
        ("qty_per_unit", "qty_per_unit"),
        ("qty_coeff", "qty_coeff"),
        ("cost_coeff", "cost_coeff"),
        ("labor_hours", "labor_hours"),
        ("qty_formula", "vor_formula"),
        ("vor_project_link", "vor_project_link"),
        ("estimate_pos", "estimate_position_no"),
    ):
        if mapped_vals.get(src_key):
            item_attrs[dst_key] = mapped_vals[src_key]

    item_record: dict[str, Any] = {
        "row_index": len(est["rows"]),
        "row_type": "item",
        "section_id": sec_stack[-1][0] if sec_stack else None,
        "section_title": sec_stack[-1][3] if sec_stack else None,
        "heading_path": [entry[3] for entry in sec_stack],
        "source_position_number": field_vals["pos"],
        "code": field_vals["code"],
        "name": label,
        "unit": raw_unit,
        "unit_base": unit_base,
        "unit_multiplier": str(unit_mult),
        "quantity": field_vals["qty"],
        "unit_price_base": field_vals["price_base"],
        "unit_price_curr": field_vals["price"],
        "total_price_base": field_vals["total_base"],
        "total_price_curr": field_vals["total"],
        "index_code": mapped_vals.get("index_code") or None,
        "index_value": mapped_vals.get("index_value") or None,
        "work_type_name": mapped_vals.get("work_type_name") or None,
        "is_deductible": is_ded,
        "cell_states": cell_states,
        "quality": None,
        "page": logical_page,
        "row": r,
        "source_location": src_loc,
        "address": address,
    }
    if item_attrs:
        item_record["attributes"] = item_attrs
    if extra_cols:
        item_record["extra_columns"] = dict(extra_cols)
    if mapped_vals.get("work_type_name"):
        wt_name = mapped_vals["work_type_name"]
        if not any(w["title"] == wt_name for w in est["work_types"]):
            est["work_types"].append({
                "work_type_id": f"wt_{len(est['work_types']) + 1}",
                "parent_id": None,
                "position": len(est["work_types"]) + 1,
                "title": wt_name,
                "overhead_code": None,
                "overhead_rate": None,
                "overhead_rate_curr": None,
                "profit_code": None,
                "profit_rate": None,
                "profit_rate_curr": None,
            })
    est["rows"].append(item_record)
    est["items"].append(item_record)
    est["rows_extracted"] = len(est["items"])
