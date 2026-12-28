"""Item and resource row builders with explicit cell_states (zero regex imports)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from adapters.extensions.structural import parse_decimal_exact

from extensions.estimates.engine.cell_parsers import (
    parse_multiplier,
    split_quantity_and_unit,
    split_two_story_cell,
)
from extensions.estimates.engine.classify import (
    classify_resource_type,
    is_deductible_label,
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
    *,
    source_sheet_name: str | None = None,
) -> None:
    raw_unit = mapped_vals.get("unit")
    u_base, u_mult, _ = normalize_unit(raw_unit, unit_aliases)
    sheet = source_sheet_name if source_sheet_name is not None else est.get("source_sheet_name")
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
        "source_sheet_name": sheet,
        "address": address,
    }
    est["items"][-1].setdefault("resources", []).append(res_rec)
    est["rows"].append(
        {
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
            "source_sheet_name": sheet,
            "address": address,
        }
    )


_EXTRA_ATTR_PAIRS = (
    ("qty_per_unit", "qty_per_unit"),
    ("qty_coeff", "qty_coeff"),
    ("cost_coeff", "cost_coeff"),
    ("labor_hours", "labor_hours"),
    ("qty_formula", "vor_formula"),
    ("vor_project_link", "vor_project_link"),
    ("estimate_pos", "estimate_position_no"),
)


def _extract_item_fields_and_states(
    mapped_vals: Mapping[str, str],
    row_cells: Mapping[int, str] | None,
    header_map: Mapping[int, str] | None,
    unit_aliases: Mapping[str, Sequence[str]] | None,
) -> tuple[dict[str, str | None], dict[str, str], str | None]:
    cell_states: dict[str, str] = {}
    field_vals: dict[str, str | None] = {}
    if row_cells is not None and header_map is not None:
        header_map_rev = {role: col for col, role in header_map.items()}
        for role in _STATE_ROLES:
            val, state = _extract_field_and_state(row_cells, header_map_rev, role)
            field_vals[role] = val
            cell_states[role] = state
    else:
        for role in _STATE_ROLES:
            raw = mapped_vals.get(role)
            field_vals[role] = raw or None
            if raw is None:
                cell_states[role] = "absent"
            elif raw.strip() == "":
                cell_states[role] = "empty"
            else:
                parsed = (
                    parse_decimal_exact(raw) if role in ("qty", "price_base", "price", "total_base", "total") else None
                )
                cell_states[role] = "zero" if (parsed is not None and parsed == Decimal("0")) else "present"

    raw_unit = field_vals["unit"]
    if raw_unit and (field_vals["qty"] is None or cell_states.get("qty") in ("absent", "empty")):
        qu = split_quantity_and_unit(raw_unit, unit_aliases)
        if qu.quantity is not None and qu.unit_raw:
            field_vals["qty"] = qu.quantity_raw
            cell_states["qty"] = qu.state
            raw_unit = qu.unit_raw
    return field_vals, cell_states, raw_unit


def _build_item_attributes(mapped_vals: Mapping[str, str]) -> dict[str, Any]:
    item_attrs: dict[str, Any] = {}
    two_story = {
        role: [parts[0], parts[1]]
        for role in ("price", "price_base", "em_base", "em_curr")
        if (raw_cell := mapped_vals.get(role)) and (parts := split_two_story_cell(raw_cell)) is not None
    }
    if two_story:
        item_attrs["two_story_cells"] = two_story
    modifiers: list[dict[str, Any]] = []
    for m_role in ("cost_coeff", "qty_coeff"):
        m_raw = mapped_vals.get(m_role)
        if m_raw:
            pm = parse_multiplier(m_raw)
            if pm.state == "present" and pm.product is not None and len(pm.factors) >= 1:
                modifiers.append(
                    {"code": m_role, "value": format(pm.product, "f"), "factors": [format(f, "f") for f in pm.factors]}
                )
    if modifiers:
        item_attrs["modifiers"] = modifiers
    cb_dict = {k: mapped_vals[k] for k in COST_BREAKDOWN_ROLES if k in mapped_vals}
    nr_sp_dict = {dst: mapped_vals[src] for src, dst in NR_SP_ROLE_MAP.items() if src in mapped_vals}
    ks3_dict = {dst: mapped_vals[src] for src, dst in KS3_ROLE_MAP.items() if src in mapped_vals}
    if cb_dict:
        item_attrs["cost_breakdown"] = cb_dict
    if nr_sp_dict:
        item_attrs["nr_sp"] = nr_sp_dict
    if ks3_dict:
        item_attrs["ks3_amounts"] = ks3_dict
    for src_key, dst_key in _EXTRA_ATTR_PAIRS:
        if mapped_vals.get(src_key):
            item_attrs[dst_key] = mapped_vals[src_key]
    return item_attrs


def _register_work_type(est: dict[str, Any], wt_name: str | None) -> None:
    if not wt_name or any(w["title"] == wt_name for w in est["work_types"]):
        return
    est["work_types"].append(
        {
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
        }
    )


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
    source_sheet_name: str | None = None,
) -> None:
    field_vals, cell_states, raw_unit = _extract_item_fields_and_states(
        mapped_vals, row_cells, header_map, unit_aliases
    )
    unit_base, unit_mult, _ = normalize_unit(raw_unit, unit_aliases)
    item_attrs = _build_item_attributes(mapped_vals)
    sheet = source_sheet_name if source_sheet_name is not None else est.get("source_sheet_name")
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
        "is_deductible": is_deductible_label(weights, label, total_dec),
        "cell_states": cell_states,
        "quality": None,
        "page": logical_page,
        "row": r,
        "source_location": src_loc,
        "source_sheet_name": sheet,
        "address": address,
    }
    if item_attrs:
        item_record["attributes"] = item_attrs
    if extra_cols:
        item_record["extra_columns"] = dict(extra_cols)
    _register_work_type(est, mapped_vals.get("work_type_name"))
    est["rows"].append(item_record)
    est["items"].append(item_record)
    est["rows_extracted"] = len(est["items"])
