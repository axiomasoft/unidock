"""Compact Wire v3 <-> Canonical Attached v2 hydrator and compactor (zero regexes)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from extensions.estimates.contracts.mapping import (
    EXT_ROW_FIELDS,
    PASSPORT_PAIRS,
    RES_TYPE_MAP,
    RES_TYPE_REV,
    ROW_TYPE_MAP,
    ROW_TYPE_REV,
    TOTAL_KIND_MAP,
    TOTAL_KIND_REV,
    attached_v2_to_unidock,
    nullable_int,
    nullable_str,
    unidock_to_attached_v2,
)

__all__ = [
    "attached_v2_to_unidock",
    "compact_v3_from_attached_v2",
    "hydrate_compact_v3",
    "normalize_composite_index_values",
    "unidock_to_attached_v2",
]


def _is_plain_decimal(s: str, sep: str) -> bool:
    if not s:
        return False
    body = s[1:] if s[0] == "-" else s
    if not body:
        return False
    parts = body.split(sep)
    return len(parts) <= 2 and all(p.isascii() and p.isdigit() for p in parts)


def _normalize_index_pair(entry: dict[str, Any]) -> dict[str, Any]:
    val = entry.get("index_value")
    if not isinstance(val, str):
        return entry
    trimmed = val.strip()
    if not trimmed:
        entry["index_value"] = None
        return entry
    if _is_plain_decimal(trimmed, "."):
        entry["index_value"] = trimmed
        return entry
    if "," in trimmed and "." not in trimmed and _is_plain_decimal(trimmed, ","):
        entry["index_value"] = trimmed.replace(",", ".")
        return entry
    existing = str(entry.get("index_code") or "").strip()
    if not existing:
        entry["index_code"] = trimmed
    elif trimmed not in existing:
        entry["index_code"] = f"{existing} ({trimmed})"
    entry["index_value"] = None
    return entry


def normalize_composite_index_values(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize comma decimals and preserve composite BIM index strings inside index_code."""
    out = dict(payload)
    estimates = out.get("estimates")
    if not isinstance(estimates, list):
        return out
    norm_ests: list[dict[str, Any]] = []
    for est in estimates:
        if not isinstance(est, Mapping):
            continue
        ec = dict(est)
        if isinstance(ec.get("rows"), list):
            new_rows: list[dict[str, Any]] = []
            for row in ec["rows"]:
                if not isinstance(row, Mapping):
                    continue
                rc = _normalize_index_pair(dict(row))
                if isinstance(rc.get("resources"), list):
                    rc["resources"] = [
                        _normalize_index_pair(dict(r)) for r in rc["resources"] if isinstance(r, Mapping)
                    ]
                new_rows.append(rc)
            ec["rows"] = new_rows
        norm_ests.append(ec)
    out["estimates"] = norm_ests
    return out


def _resolve_location(
    row: Mapping[str, Any], default_sheet: str | None, default_page: int | None, fallback: int
) -> str:
    loc = row.get("loc") or row.get("source_location")
    if isinstance(loc, str) and loc:
        return loc
    sheet = row.get("sh") if isinstance(row.get("sh"), str) else default_sheet
    line = row.get("ln") if isinstance(row.get("ln"), int) else fallback
    if sheet:
        return f"sheet:{sheet}:row:{line}"
    page = row.get("pg") if isinstance(row.get("pg"), int) else (default_page or 1)
    return f"page:{page}:line:{line}"


def _hydrate_resources(raw_res: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_res, list):
        return []
    out: list[dict[str, Any]] = []
    for res in raw_res:
        if isinstance(res, list):
            rtype = RES_TYPE_MAP.get(str(res[0] if res else "MT"), "other")
            out.append(
                {
                    "resource_type": rtype,
                    "code": nullable_str(res[1] if len(res) > 1 else None),
                    "name": str(res[2] if len(res) > 2 else ""),
                    "unit": nullable_str(res[3] if len(res) > 3 else None),
                    "quantity": nullable_str(res[4] if len(res) > 4 else None),
                    "is_deductible": bool(res[7]) if len(res) > 7 else False,
                    "price_base": nullable_str(res[6] if len(res) > 6 else None),
                    "price_curr": nullable_str(res[5] if len(res) > 5 else None),
                    "index_code": None,
                    "index_value": None,
                    "transport_cost": None,
                    "zsr_cost": None,
                }
            )
        elif isinstance(res, Mapping):
            raw_t = res.get("rt") if res.get("rt") is not None else res.get("resource_type", "material")
            out.append(
                {
                    "resource_type": RES_TYPE_MAP.get(str(raw_t), "other"),
                    "code": nullable_str(res.get("c", res.get("code"))),
                    "name": str(res.get("n", res.get("name")) or ""),
                    "unit": nullable_str(res.get("u", res.get("unit"))),
                    "quantity": nullable_str(res.get("q", res.get("quantity"))),
                    "is_deductible": bool(res.get("dd", res.get("is_deductible", False))),
                    "price_base": nullable_str(res.get("pb", res.get("price_base"))),
                    "price_curr": nullable_str(res.get("pc", res.get("price_curr"))),
                    "index_code": nullable_str(res.get("ic", res.get("index_code"))),
                    "index_value": nullable_str(res.get("iv", res.get("index_value"))),
                    "transport_cost": nullable_str(res.get("tc", res.get("transport_cost"))),
                    "zsr_cost": nullable_str(res.get("zc", res.get("zsr_cost"))),
                }
            )
    return out


def _hydrate_row(
    raw_row: Mapping[str, Any], default_sheet: str | None, default_page: int | None, r_idx: int
) -> dict[str, Any]:
    eq_raw = raw_row.get("eq")
    eq = (
        {
            "transport_cost": nullable_str(eq_raw.get("tc", eq_raw.get("transport_cost"))),
            "zsr_cost": nullable_str(eq_raw.get("zc", eq_raw.get("zsr_cost"))),
        }
        if isinstance(eq_raw, Mapping)
        else (
            {"transport_cost": nullable_str(raw_row.get("tc")), "zsr_cost": nullable_str(raw_row.get("zc"))}
            if ("tc" in raw_row or "zc" in raw_row)
            else None
        )
    )
    mods: list[dict[str, Any]] = []
    for m in raw_row.get("md") or ():
        if isinstance(m, list) and len(m) >= 2 and nullable_str(m[1]) is not None:
            mods.append(
                {"code": nullable_str(m[0]), "value": str(m[1]), "kind": nullable_str(m[2] if len(m) > 2 else None)}
            )
        elif isinstance(m, Mapping) and nullable_str(m.get("v", m.get("value"))) is not None:
            mods.append(
                {
                    "code": nullable_str(m.get("c", m.get("code"))),
                    "value": str(m.get("v", m.get("value"))),
                    "kind": nullable_str(m.get("k", m.get("kind"))),
                }
            )
    ks3_raw = raw_row.get("ks3")
    ks3 = (
        {
            "since_start": nullable_str(ks3_raw[0] if len(ks3_raw) > 0 else None),
            "since_year_start": nullable_str(ks3_raw[1] if len(ks3_raw) > 1 else None),
            "reporting_period": nullable_str(ks3_raw[2] if len(ks3_raw) > 2 else None),
        }
        if isinstance(ks3_raw, list)
        else (
            {
                "since_start": nullable_str(ks3_raw.get("ss", ks3_raw.get("since_start"))),
                "since_year_start": nullable_str(ks3_raw.get("sy", ks3_raw.get("since_year_start"))),
                "reporting_period": nullable_str(ks3_raw.get("rp", ks3_raw.get("reporting_period"))),
            }
            if isinstance(ks3_raw, Mapping)
            else None
        )
    )
    ql_raw = raw_row.get("ql")
    ql = (
        {"reason": "unreadable", "fields": [str(f) for f in (ql_raw.get("f") or ql_raw.get("fields") or ())]}
        if isinstance(ql_raw, Mapping)
        else None
    )
    canon_row: dict[str, Any] = {
        "row_index": nullable_int(raw_row.get("i")) or r_idx,
        "row_type": ROW_TYPE_MAP.get(str(raw_row.get("t", "item")), "item"),
        "source_position_number": nullable_str(raw_row.get("p")),
        "code": nullable_str(raw_row.get("c")),
        "name": str(raw_row.get("n") or ""),
        "unit": nullable_str(raw_row.get("u")),
        "quantity": nullable_str(raw_row.get("q")),
        "is_deductible": bool(raw_row.get("dd", False)),
        "unit_price_base": nullable_str(raw_row.get("ub")),
        "unit_price_curr": nullable_str(raw_row.get("cu")),
        "index_code": nullable_str(raw_row.get("ic")),
        "index_value": nullable_str(raw_row.get("iv")),
        "total_price_base": nullable_str(raw_row.get("tb")),
        "total_price_curr": nullable_str(raw_row.get("ct")),
        "work_type_name": nullable_str(raw_row.get("wt")),
        "vor_formula": nullable_str(raw_row.get("vf", raw_row.get("qf"))),
        "vor_project_link": nullable_str(raw_row.get("vl")),
        "equipment_costs": eq,
        "modifiers": mods,
        "ks3_amounts": ks3,
        "quality": ql,
        "source_location": _resolve_location(raw_row, default_sheet, default_page, r_idx),
        "resources": _hydrate_resources(raw_row.get("rs")),
    }
    for short, full in EXT_ROW_FIELDS:
        if short in raw_row and raw_row[short] is not None:
            canon_row[full] = nullable_str(raw_row[short])
    if isinstance(raw_row.get("nrt"), int):
        canon_row["nr_table_item"] = raw_row["nrt"]
    return canon_row


def hydrate_compact_v3(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Hydrate Compact Wire v3 (`e`/`r`/`tt`) into Canonical Attached Estimate v2 (`estimates[]`)."""
    data = (
        payload["payload"]
        if (isinstance(payload.get("payload"), Mapping) and "estimates" not in payload and "e" not in payload)
        else payload
    )
    if isinstance(data.get("estimates"), list):
        return normalize_composite_index_values(data)
    raw_estimates = data.get("e")
    if not isinstance(raw_estimates, list):
        raise ValueError("expected_estimates_or_compact_e")

    estimates: list[dict[str, Any]] = []
    for idx, est in enumerate(raw_estimates, 1):
        if not isinstance(est, Mapping):
            continue
        default_sheet = est.get("sh") if isinstance(est.get("sh"), str) else None
        default_page = nullable_int(est.get("pg"))
        raw_pp = est.get("pp")
        pp = raw_pp if isinstance(raw_pp, Mapping) else {}
        passport: dict[str, Any] = {full: nullable_str(pp.get(short, pp.get(full))) for short, full in PASSPORT_PAIRS}
        passport["base_year"] = nullable_int(pp.get("by", pp.get("base_year")))
        passport["unit_scale_rub"] = 1000 if pp.get("us", pp.get("unit_scale_rub", 1)) in (1000, "1000") else 1
        passport["rows_expected"] = nullable_int(pp.get("re", pp.get("rows_expected")))
        rows = [
            _hydrate_row(r, default_sheet, default_page, ri)
            for ri, r in enumerate(est.get("r") or (), 1)
            if isinstance(r, Mapping)
        ]
        totals = [
            {
                "node_id": str(n.get("id") or f"t{ti}"),
                "parent_id": nullable_str(n.get("pid")),
                "label": str(n.get("l", n.get("label")) or ""),
                "kind": TOTAL_KIND_MAP.get(str(n.get("k", n.get("kind"))), str(n.get("k", n.get("kind"))))
                if nullable_str(n.get("k", n.get("kind"))) is not None
                else None,
                "rate": nullable_str(n.get("rt", n.get("rate"))),
                "value": nullable_str(n.get("v", n.get("value"))),
                "chapter_number": nullable_int(n.get("ch", n.get("chapter_number"))),
                "source_location": _resolve_location(n, default_sheet, default_page, ti),
            }
            for ti, n in enumerate(est.get("tt") or (), 1)
            if isinstance(n, Mapping)
        ]
        estimates.append(
            {
                "ordinal": nullable_int(est.get("o")) or idx,
                "estimate_number": nullable_str(est.get("en")),
                "currency": str(est.get("cur") or "RUB"),
                "source_sheet_name": default_sheet,
                "source_row_start": nullable_int(est.get("rs")),
                "source_row_end": nullable_int(est.get("re")),
                "source_page_start": nullable_int(est.get("ps")) or default_page,
                "source_page_end": nullable_int(est.get("pe")) or default_page,
                "total_amount": nullable_str(est.get("ta")),
                "passport": passport,
                "rows": rows,
                "totals": totals,
            }
        )
    return normalize_composite_index_values({"estimates": estimates})


_COMPACT_ROW_SCALAR_PAIRS = (
    ("p", "source_position_number"),
    ("c", "code"),
    ("u", "unit"),
    ("q", "quantity"),
    ("ub", "unit_price_base"),
    ("cu", "unit_price_curr"),
    ("ic", "index_code"),
    ("iv", "index_value"),
    ("tb", "total_price_base"),
    ("ct", "total_price_curr"),
    ("wt", "work_type_name"),
    ("vf", "vor_formula"),
    ("vl", "vor_project_link"),
)


def _compact_v3_row(row: Mapping[str, Any]) -> dict[str, Any]:
    rr: dict[str, Any] = {
        "i": row["row_index"],
        "t": ROW_TYPE_REV.get(row.get("row_type", "item"), "P"),
        "n": row.get("name", ""),
        "loc": row.get("source_location", ""),
    }
    for short, full in (*_COMPACT_ROW_SCALAR_PAIRS, *EXT_ROW_FIELDS):
        if row.get(full) is not None:
            rr[short] = row[full]
    if row.get("is_deductible"):
        rr["dd"] = True
    if row.get("nr_table_item") is not None:
        rr["nrt"] = row["nr_table_item"]
    if row.get("equipment_costs"):
        rr["eq"] = {
            k: row["equipment_costs"][v]
            for k, v in (("tc", "transport_cost"), ("zc", "zsr_cost"))
            if row["equipment_costs"].get(v) is not None
        }
    if row.get("modifiers"):
        rr["md"] = [[m.get("code"), m["value"], m.get("kind")] for m in row["modifiers"]]
    if row.get("ks3_amounts"):
        ks = row["ks3_amounts"]
        rr["ks3"] = [ks.get("since_start"), ks.get("since_year_start"), ks.get("reporting_period")]
    if row.get("resources"):
        rr["rs"] = [
            {
                k: v
                for k, v in (
                    ("rt", RES_TYPE_REV.get(rs.get("resource_type", "material"), "MT")),
                    ("c", rs.get("code")),
                    ("n", rs.get("name")),
                    ("u", rs.get("unit")),
                    ("q", rs.get("quantity")),
                    ("dd", True if rs.get("is_deductible") else None),
                    ("pb", rs.get("price_base")),
                    ("pc", rs.get("price_curr")),
                    ("ic", rs.get("index_code")),
                    ("iv", rs.get("index_value")),
                    ("tc", rs.get("transport_cost")),
                    ("zc", rs.get("zsr_cost")),
                )
                if v is not None
            }
            for rs in row["resources"]
        ]
    return rr


def compact_v3_from_attached_v2(attached: Mapping[str, Any]) -> dict[str, Any]:
    """Encode Canonical Attached v2 into sparse Compact Wire v3 (omitting null/false/[])."""
    compact_ests: list[dict[str, Any]] = []
    for est in attached.get("estimates") or ():
        pp_in = est.get("passport") or {}
        pp_out = {short: pp_in[full] for short, full in PASSPORT_PAIRS if pp_in.get(full) is not None}
        if pp_in.get("base_year") is not None:
            pp_out["by"] = pp_in["base_year"]
        if pp_in.get("unit_scale_rub") == 1000:
            pp_out["us"] = 1000
        if pp_in.get("rows_expected") is not None:
            pp_out["re"] = pp_in["rows_expected"]
        r_out = [_compact_v3_row(row) for row in (est.get("rows") or ())]
        tt_out = [
            {
                k: v
                for k, v in (
                    ("id", t["node_id"]),
                    ("pid", t.get("parent_id")),
                    ("l", t.get("label", "")),
                    ("k", TOTAL_KIND_REV.get(t.get("kind", ""), t.get("kind"))),
                    ("rt", t.get("rate")),
                    ("v", t.get("value")),
                    ("ch", t.get("chapter_number")),
                    ("loc", t.get("source_location")),
                )
                if v is not None
            }
            for t in est.get("totals") or ()
        ]
        ce: dict[str, Any] = {"o": est.get("ordinal", 1), "cur": est.get("currency", "RUB"), "r": r_out, "tt": tt_out}
        for short, full in (
            ("en", "estimate_number"),
            ("sh", "source_sheet_name"),
            ("rs", "source_row_start"),
            ("re", "source_row_end"),
            ("ps", "source_page_start"),
            ("pe", "source_page_end"),
            ("ta", "total_amount"),
        ):
            if est.get(full) is not None:
                ce[short] = est[full]
        if pp_out:
            ce["pp"] = pp_out
        compact_ests.append(ce)
    return {"e": compact_ests}
