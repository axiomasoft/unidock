"""Shared field maps and converters between Attached v2 and unidock estimates schema."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
import math
from typing import Any

from extensions.estimates.contracts.mapping_provenance import (
    ESTIMATE_PROVENANCE_KEYS,
    RESOURCE_PROVENANCE_KEYS,
    ROW_PROVENANCE_KEYS,
    TOTAL_PROVENANCE_KEYS,
    attach_provenance,
    merge_extra_attrs,
    restore_estimate_provenance,
    restore_row_provenance,
)

ROW_TYPE_MAP: Mapping[str, str] = {
    "S": "section_header",
    "SH": "section_header",
    "SS": "subsection_header",
    "P": "item",
    "I": "item",
    "R": "item",
    "M": "item",
    "E": "item",
    "T": "subtotal",
    "ST": "subtotal",
    "SM": "summary_row",
    "section_header": "section_header",
    "subsection_header": "subsection_header",
    "item": "item",
    "subtotal": "subtotal",
    "summary_row": "summary_row",
}
ROW_TYPE_REV: Mapping[str, str] = {
    "section_header": "S",
    "subsection_header": "SS",
    "item": "P",
    "subtotal": "T",
    "summary_row": "SM",
}
RES_TYPE_MAP: Mapping[str, str] = {
    "L": "labor",
    "M": "machine",
    "MT": "material",
    "E": "equipment",
    "O": "overhead",
    "X": "other",
    "labor": "labor",
    "machine": "machine",
    "material": "material",
    "equipment": "equipment",
    "overhead": "overhead",
    "other": "other",
}
RES_TYPE_REV: Mapping[str, str] = {
    "labor": "L",
    "machine": "M",
    "material": "MT",
    "equipment": "E",
    "overhead": "O",
    "other": "X",
}
TOTAL_KIND_MAP: Mapping[str, str] = {
    "dc": "direct_costs",
    "lb": "labor",
    "ms": "machinist_salary",
    "mt": "materials",
    "mc": "machines",
    "eq": "equipment",
    "oh": "overhead",
    "pr": "profit",
    "lm": "limited",
    "cr": "contingency_reserve",
    "snv": "subtotal_no_vat",
    "ivc": "input_vat_compensation",
    "swc": "subtotal_with_compensation",
    "vat": "vat",
    "gt": "grand_total",
    "ri": "returnable_informational",
    "add": "additional",
    "oth": "other",
}
TOTAL_KIND_REV: Mapping[str, str] = {v: k for k, v in TOTAL_KIND_MAP.items()}
EXT_ROW_FIELDS = (
    ("ft", "fot_curr"),
    ("nrb", "nr_rate_base"),
    ("nrc", "nr_coeff"),
    ("nr", "nr_rate_applied"),
    ("nt", "nr_amount"),
    ("spb", "sp_rate_base"),
    ("spc", "sp_coeff"),
    ("sr", "sp_rate_applied"),
    ("st", "sp_amount"),
)
PASSPORT_PAIRS = (
    ("et", "estimate_type"),
    ("ref", "reference"),
    ("tg", "target"),
    ("fv", "form_variant"),
    ("cm", "calc_method"),
    ("tr", "tax_regime"),
    ("vr", "vat_rate"),
    ("ivc", "input_vat_compensation_amount"),
    ("pl", "price_level"),
    ("rb", "regulatory_base"),
    ("ra", "regulatory_amendments"),
    ("fd", "frsn_date"),
    ("il", "index_letter"),
    ("guid", "estimate_guid"),
    ("obj", "object_name"),
    ("addr", "address"),
    ("sw", "software"),
    ("dn", "document_number"),
    ("dd", "document_date"),
    ("ps", "period_start"),
    ("pe", "period_end"),
    ("cn", "contract_number"),
    ("cd", "contract_date"),
    ("lhw", "labor_hours_workers"),
    ("lhm", "labor_hours_machinists"),
)


def nullable_str(val: Any) -> str | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, str):
        return val
    if isinstance(val, (int, Decimal)):
        return str(val)
    if isinstance(val, float) and math.isfinite(val):
        return format(Decimal(f"{val:.15g}"), "f")
    return None


def nullable_int(val: Any) -> int | None:
    return val if isinstance(val, int) and not isinstance(val, bool) else None


def attached_v2_to_unidock(est: Mapping[str, Any], *, source_address: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Convert one Canonical Attached Estimate v2 object into unidock estimates schema.json shape."""
    pp = dict(est.get("passport") or {})
    if "estimate_type" in pp and "type" not in pp and pp["estimate_type"] is not None:
        pp["type"] = pp["estimate_type"]
    rows_out: list[dict[str, Any]] = []
    items_out: list[dict[str, Any]] = []
    for row in est.get("rows") or ():
        attrs: dict[str, Any] = {}
        for k in ("vor_formula", "vor_project_link", "ks3_amounts", "modifiers"):
            if row.get(k):
                attrs[k] = row[k]
        if isinstance(row.get("equipment_costs"), Mapping):
            if row["equipment_costs"].get("transport_cost") is not None:
                attrs["equipment_transport_cost"] = row["equipment_costs"]["transport_cost"]
            if row["equipment_costs"].get("zsr_cost") is not None:
                attrs["equipment_zsr_cost"] = row["equipment_costs"]["zsr_cost"]
        nr_sp = {k: row[k] for k in ("fot_curr", "nr_rate_base", "nr_coeff", "nr_rate_applied", "nr_amount", "nr_table_item", "sp_rate_base", "sp_coeff", "sp_rate_applied", "sp_amount") if row.get(k) is not None}
        if nr_sp:
            attrs["nr_sp"] = nr_sp
        resources = []
        for r in row.get("resources") or ():
            res_rec: dict[str, Any] = {
                "resource_type": str(r.get("resource_type") or "other"),
                "is_deductible": bool(r.get("is_deductible", False)),
                "code": r.get("code"),
                "name": str(r.get("name") or ""),
                "unit": r.get("unit"),
                "quantity": r.get("quantity"),
                "price_base": r.get("price_base"),
                "price_curr": r.get("price_curr"),
                "index_code": r.get("index_code"),
                "index_value": r.get("index_value"),
                "transport_cost": r.get("transport_cost"),
                "zsr_cost": r.get("zsr_cost"),
            }
            attach_provenance(r, res_rec, RESOURCE_PROVENANCE_KEYS)
            resources.append(res_rec)
        rec: dict[str, Any] = {
            "row_index": int(row["row_index"]),
            "row_type": row.get("row_type") or "item",
            "source_position_number": row.get("source_position_number"),
            "code": row.get("code"),
            "name": str(row.get("name") or ""),
            "unit": row.get("unit"),
            "quantity": row.get("quantity"),
            "unit_price_base": row.get("unit_price_base"),
            "unit_price_curr": row.get("unit_price_curr"),
            "total_price_base": row.get("total_price_base"),
            "total_price_curr": row.get("total_price_curr"),
            "index_code": row.get("index_code"),
            "index_value": row.get("index_value"),
            "work_type_name": row.get("work_type_name"),
            "is_deductible": bool(row.get("is_deductible", False)),
            "resources": resources,
            "quality": row.get("quality"),
            "source_location": row.get("source_location"),
            "address": dict(source_address) if source_address else None,
        }
        if attrs:
            rec["attributes"] = attrs
        restore_row_provenance(row, rec, fallback_address=source_address)
        rows_out.append(rec)
        if rec["row_type"] == "item":
            items_out.append(rec)
    totals_out = []
    for idx, t in enumerate(est.get("totals") or (), 1):
        tot_rec: dict[str, Any] = {
            "node_id": str(t["node_id"]),
            "parent_id": t.get("parent_id"),
            "position": idx,
            "label": str(t.get("label") or ""),
            "kind": t.get("kind"),
            "amount": t.get("value"),
            "rate": t.get("rate"),
            "chapter_number": t.get("chapter_number"),
            "source_location": t.get("source_location"),
        }
        attach_provenance(t, tot_rec, TOTAL_PROVENANCE_KEYS)
        totals_out.append(tot_rec)
    result: dict[str, Any] = {
        "estimate_id": f"est_{est.get('ordinal', 1)}",
        "ordinal": int(est.get("ordinal", 1)),
        "estimate_number": est.get("estimate_number"),
        "currency": est.get("currency") or "RUB",
        "base_year": pp.get("base_year"),
        "price_level": pp.get("price_level"),
        "regulatory_base": pp.get("regulatory_base"),
        "calc_method": pp.get("calc_method"),
        "tax_regime": pp.get("tax_regime"),
        "tax_rate": pp.get("vat_rate"),
        "total_amount": est.get("total_amount"),
        "labor_hours_workers": pp.get("labor_hours_workers"),
        "labor_hours_machinists": pp.get("labor_hours_machinists"),
        "document_number": pp.get("document_number"),
        "document_date": pp.get("document_date"),
        "period_start": pp.get("period_start"),
        "period_end": pp.get("period_end"),
        "source_sheet_name": est.get("source_sheet_name"),
        "source_row_start": est.get("source_row_start"),
        "source_row_end": est.get("source_row_end"),
        "source_page_start": est.get("source_page_start"),
        "source_page_end": est.get("source_page_end"),
        "rows_expected": pp.get("rows_expected"),
        "rows_extracted": len(items_out),
        "source_address": dict(source_address) if source_address else None,
        "passport": pp,
        "rows": rows_out,
        "items": items_out,
        "totals": totals_out,
    }
    restore_estimate_provenance(est, result, fallback_address=source_address)
    return result


def unidock_to_attached_v2(
    est: Mapping[str, Any],
    *,
    include_provenance: bool = False,
) -> dict[str, Any]:
    """Convert one unidock EstimateExtension entity into Canonical Attached Estimate v2 shape.

    When `include_provenance=True`, performs a lossless export preserving `address/1`,
    `sections[]`, `columns[]`, `work_types[]`, `gaps[]`, `validation_status`, `validation_notes`,
    `stitch_report`, `unit_base`, `unit_multiplier`, `extra_columns`, `cell_states`, and metadata.
    """
    pp_in = dict(est.get("passport") or {})
    passport: dict[str, Any] = {full: pp_in.get(full) for _, full in PASSPORT_PAIRS}
    passport["estimate_type"] = pp_in.get("estimate_type") or pp_in.get("type")
    for field in (
        "calc_method", "tax_regime", "price_level", "regulatory_base",
        "labor_hours_workers", "labor_hours_machinists",
        "document_number", "document_date", "period_start", "period_end",
    ):
        passport[field] = est.get(field) or pp_in.get(field)
    passport["vat_rate"] = est.get("tax_rate") or pp_in.get("vat_rate")
    passport["base_year"] = est.get("base_year") if est.get("base_year") is not None else pp_in.get("base_year")
    passport["unit_scale_rub"] = 1000 if pp_in.get("unit_scale_rub") == 1000 else 1
    passport["rows_expected"] = est.get("rows_expected") if est.get("rows_expected") is not None else pp_in.get("rows_expected")

    rows_out: list[dict[str, Any]] = []
    for idx, row in enumerate(est.get("rows") or est.get("items") or (), 1):
        attrs = row.get("attributes") if isinstance(row.get("attributes"), Mapping) else {}
        t_cost, z_cost = attrs.get("equipment_transport_cost"), attrs.get("equipment_zsr_cost")
        eq = {"transport_cost": t_cost, "zsr_cost": z_cost} if (t_cost is not None or z_cost is not None) else None
        out_row: dict[str, Any] = {
            "row_index": int(row.get("row_index", idx)),
            "row_type": str(row.get("row_type") or "item"),
            "source_position_number": row.get("source_position_number"),
            "code": row.get("code"),
            "name": str(row.get("name") or ""),
            "unit": row.get("unit"),
            "quantity": row.get("quantity"),
            "is_deductible": bool(row.get("is_deductible", False)),
            "unit_price_base": row.get("unit_price_base"),
            "unit_price_curr": row.get("unit_price_curr"),
            "index_code": row.get("index_code"),
            "index_value": row.get("index_value"),
            "total_price_base": row.get("total_price_base"),
            "total_price_curr": row.get("total_price_curr"),
            "work_type_name": row.get("work_type_name"),
            "vor_formula": attrs.get("vor_formula"),
            "vor_project_link": attrs.get("vor_project_link"),
            "equipment_costs": eq,
            "modifiers": list(attrs.get("modifiers") or ()),
            "ks3_amounts": attrs.get("ks3_amounts"),
            "quality": row.get("quality"),
            "source_location": str(row.get("source_location") or f"page:{row.get('page', 1)}:line:{idx}"),
        }
        res_out: list[dict[str, Any]] = []
        for r in row.get("resources") or ():
            r_rec: dict[str, Any] = {
                "resource_type": str(r.get("resource_type") or "other"),
                "code": r.get("code"),
                "name": str(r.get("name") or ""),
                "unit": r.get("unit"),
                "quantity": r.get("quantity"),
                "is_deductible": bool(r.get("is_deductible", False)),
                "price_base": r.get("price_base"),
                "price_curr": r.get("price_curr"),
                "index_code": r.get("index_code"),
                "index_value": r.get("index_value"),
                "transport_cost": r.get("transport_cost"),
                "zsr_cost": r.get("zsr_cost"),
            }
            if include_provenance:
                attach_provenance(r, r_rec, RESOURCE_PROVENANCE_KEYS)
            res_out.append(r_rec)
        out_row["resources"] = res_out
        if include_provenance:
            attach_provenance(row, out_row, ROW_PROVENANCE_KEYS)
            merge_extra_attrs(attrs, out_row)
        nr_sp = attrs.get("nr_sp") if isinstance(attrs.get("nr_sp"), Mapping) else {}
        for _, full in EXT_ROW_FIELDS:
            if nr_sp.get(full) is not None:
                out_row[full] = nr_sp[full]
        if nr_sp.get("nr_table_item") is not None:
            out_row["nr_table_item"] = nr_sp["nr_table_item"]
        rows_out.append(out_row)

    totals_out: list[dict[str, Any]] = []
    for idx, t in enumerate(est.get("totals") or (), 1):
        t_rec: dict[str, Any] = {
            "node_id": str(t["node_id"]),
            "parent_id": t.get("parent_id"),
            "label": str(t.get("label") or ""),
            "kind": t.get("kind"),
            "rate": t.get("rate"),
            "value": t.get("amount", t.get("value")),
            "chapter_number": t.get("chapter_number"),
            "source_location": str(t.get("source_location") or f"total:{idx}"),
        }
        if include_provenance:
            attach_provenance(t, t_rec, TOTAL_PROVENANCE_KEYS)
        totals_out.append(t_rec)
    out: dict[str, Any] = {
        "ordinal": int(est.get("ordinal", 1)),
        "estimate_number": est.get("estimate_number"),
        "currency": str(est.get("currency") or "RUB"),
        "source_sheet_name": est.get("source_sheet_name"),
        "source_row_start": est.get("source_row_start"),
        "source_row_end": est.get("source_row_end"),
        "source_page_start": est.get("source_page_start"),
        "source_page_end": est.get("source_page_end"),
        "total_amount": est.get("total_amount"),
        "passport": passport,
        "rows": rows_out,
        "totals": totals_out,
    }
    if include_provenance:
        attach_provenance(est, out, ESTIMATE_PROVENANCE_KEYS)
    return out
