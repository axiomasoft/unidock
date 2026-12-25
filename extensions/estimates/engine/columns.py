"""Header role mapping, structural/math column inference, and column definition builders."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from adapters.extensions.structural import discover_arithmetic_triples

from extensions.estimates.engine.classify import norm_text
from extensions.estimates.training.classifiers import LinearMultiClassHead

COST_BREAKDOWN_ROLES = (
    "ozp_base",
    "ozp_curr",
    "em_base",
    "em_curr",
    "zpm_base",
    "zpm_curr",
    "mat_base",
    "mat_curr",
    "direct_costs_curr",
)

NR_SP_ROLE_MAP = {
    "fot_curr": "fot_curr",
    "nr_rate": "nr_rate_applied",
    "nr_amount": "nr_amount",
    "sp_rate": "sp_rate_applied",
    "sp_amount": "sp_amount",
}

KS3_ROLE_MAP = {
    "ks3_from_start": "since_start",
    "ks3_ytd": "since_year_start",
    "ks3_period": "reporting_period",
}

ROLE_VALUE_META: Mapping[str, tuple[str, str]] = {
    "pos": ("code", "none"),
    "estimate_pos": ("code", "none"),
    "code": ("code", "none"),
    "name": ("text", "none"),
    "unit": ("unit", "none"),
    "qty_per_unit": ("decimal", "none"),
    "qty_coeff": ("decimal", "none"),
    "qty": ("decimal", "none"),
    "qty_formula": ("formula", "none"),
    "price_base": ("decimal", "base"),
    "cost_coeff": ("decimal", "none"),
    "total_base": ("decimal", "base"),
    "index_code": ("code", "none"),
    "index_value": ("index", "none"),
    "price": ("decimal", "current"),
    "total": ("decimal", "current"),
    "labor_hours": ("decimal", "none"),
    "ozp_base": ("decimal", "base"),
    "ozp_curr": ("decimal", "current"),
    "em_base": ("decimal", "base"),
    "em_curr": ("decimal", "current"),
    "zpm_base": ("decimal", "base"),
    "zpm_curr": ("decimal", "current"),
    "mat_base": ("decimal", "base"),
    "mat_curr": ("decimal", "current"),
    "direct_costs_curr": ("decimal", "current"),
    "fot_curr": ("decimal", "current"),
    "nr_rate": ("percent", "current"),
    "nr_amount": ("decimal", "current"),
    "sp_rate": ("percent", "current"),
    "sp_amount": ("decimal", "current"),
    "ks3_from_start": ("decimal", "current"),
    "ks3_ytd": ("decimal", "current"),
    "ks3_period": ("decimal", "current"),
    "vor_project_link": ("text", "none"),
    "work_type_name": ("text", "none"),
}


def match_column_role(text: str, role_tokens: Mapping[str, Sequence[str]]) -> str | None:
    low = norm_text(text)
    if not low:
        return None
    best_role: str | None = None
    best_len = 0
    for role, tokens in role_tokens.items():
        for tok in tokens:
            nt = norm_text(tok)
            if nt and nt in low and len(nt) > best_len:
                best_role = role
                best_len = len(nt)
    return best_role


def map_header_row(
    rows: Sequence[tuple[int, Mapping[int, str]]],
    role_tokens: Mapping[str, Sequence[str]],
    col_head: LinearMultiClassHead,
    conf_threshold: float,
) -> tuple[dict[int, str], int | None, dict[int, str], float]:
    best: tuple[dict[int, str], int | None, dict[int, str], float] = ({}, None, {}, 0.0)
    for r, row in rows:
        mapped: dict[int, str] = {}
        used_roles: set[str] = set()
        for col, text in row.items():
            role = match_column_role(text, role_tokens)
            if role is not None and role not in used_roles:
                mapped[col] = role
                used_roles.add(role)
                continue
            if col_head.is_trained():
                pred, pconf = col_head.predict(text)
                if pred is not None and pconf >= conf_threshold and pred not in used_roles:
                    mapped[col] = pred
                    used_roles.add(pred)
        has_value_col = bool(used_roles & {"total", "total_base", "ks3_period", "qty"})
        if len(mapped) >= 3 and "name" in used_roles and has_value_col:
            conf = min(1.0, len(mapped) / 5.0)
            if conf > best[3]:
                best = (mapped, r, dict(row), conf)
    return best


def map_by_structure_and_math(
    rows: Sequence[tuple[int, Mapping[int, str]]],
    sig: Sequence[str],
    tolerance: Decimal,
) -> tuple[dict[int, str], float]:
    triples = discover_arithmetic_triples(rows, tolerance=tolerance)
    if not triples:
        return {}, 0.0
    ca, cb, cc, ratio = triples[0]
    if ratio < 0.5:
        return {}, ratio
    mapped: dict[int, str] = {ca: "qty", cb: "price", cc: "total"}
    for idx, kind in enumerate(sig):
        if idx in mapped:
            continue
        if kind == "text" and "name" not in mapped.values():
            mapped[idx] = "name"
        elif kind == "index" and "pos" not in mapped.values():
            mapped[idx] = "pos"
    return mapped, min(0.95, 0.5 + 0.45 * ratio)


def build_column_definitions(
    table: Mapping[str, Any],
    header_map: Mapping[int, str],
    header_texts: Mapping[int, str],
    table_id: str,
) -> tuple[list[dict[str, Any]], dict[int, str]]:
    """Produces universal column definitions for ALL table columns (recognized + custom)."""
    ncols = int(table.get("cols", 0))
    all_cols = sorted(set(range(ncols)) | set(header_map.keys()) | set(header_texts.keys()))
    defs: list[dict[str, Any]] = []
    custom_keys: dict[int, str] = {}
    for col in all_cols:
        role = header_map.get(col)
        col_key = role if role is not None else f"col_{col}"
        if role is None:
            custom_keys[col] = col_key
        val_type, price_level = ROLE_VALUE_META.get(role, ("text", "none")) if role else ("text", "none")
        defs.append({
            "col_key": col_key,
            "col_index": col,
            "col_number": str(col + 1),
            "header_text": header_texts.get(col, ""),
            "role": role,
            "value_type": val_type,
            "price_level": price_level,
            "unit": None,
            "table_id": table_id,
        })
    return defs, custom_keys
