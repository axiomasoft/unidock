"""Structured extraction for hidden Smeta.ru sheets (Source, SmtRes, EtalonRes, ClcRes).

Zero regex imports, exact Decimal math, strict 4-state preservation (zero/empty/absent/gap),
and full `address/1` provenance.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from adapters.extensions.base import DomainBlock
from adapters.extensions.structural import table_rows

from extensions.estimates.engine.classify import (
    classify_resource_type,
    is_deductible_label,
    is_smeta_ru_structured_sheet,
    norm_text,
)
from extensions.estimates.engine.records import new_estimate
from extensions.estimates.normalization.units import normalize_unit
from extensions.estimates.parsers.xml_common import parse_four_state_decimal

_NUMERIC_ROLES = ("qty", "price_base", "price", "total_base", "total")
_STATE_ROLES = ("pos", "code", "name", "unit", *_NUMERIC_ROLES)


@dataclass(frozen=True)
class SmetaRuSheetPolicy:
    primary_sheets: frozenset[str]
    resource_sheets: frozenset[str]
    column_tokens: Mapping[str, tuple[str, ...]]

    @classmethod
    def from_weights(cls, weights: Mapping[str, Any]) -> SmetaRuSheetPolicy:
        svc = weights.get("service_sheets") or {}
        primary = frozenset(norm_text(s) for s in svc.get("smeta_ru_primary_sheets", ()))
        res = frozenset(norm_text(s) for s in svc.get("smeta_ru_resource_sheets", ()))
        raw_cols = weights.get("smeta_ru_column_tokens") or {}
        col_toks = {str(role): tuple(norm_text(t) for t in toks) for role, toks in raw_cols.items()}
        return cls(primary_sheets=primary, resource_sheets=res, column_tokens=col_toks)


@dataclass(frozen=True)
class SmetaRuExtractionResult:
    estimates: tuple[dict[str, Any], ...]
    orphan_resources: tuple[dict[str, Any], ...]
    gaps: tuple[dict[str, Any], ...]
    consumed_block_ids: frozenset[str]


def _match_smeta_role(header: str, policy: SmetaRuSheetPolicy) -> str | None:
    low = norm_text(header)
    if not low:
        return None
    best_role: str | None = None
    best_score = 0
    for role, tokens in policy.column_tokens.items():
        for tok in tokens:
            if not tok:
                continue
            if low == tok:
                return role
            # Punctuation-only tokens label a column only when the entire cell matches.
            if tok in low and len(tok) > best_score and any(char.isalnum() for char in tok):
                best_role = role
                best_score = len(tok)
    return best_role


def _find_header_row(
    rows: Sequence[tuple[int, Mapping[int, str]]],
    policy: SmetaRuSheetPolicy,
) -> tuple[dict[int, str], int | None, dict[int, str]]:
    best_map: dict[int, str] = {}
    best_row: int | None = None
    best_texts: dict[int, str] = {}
    for r_idx, row in rows[:10]:
        mapped: dict[int, str] = {}
        used: set[str] = set()
        for col, text in row.items():
            role = _match_smeta_role(text, policy)
            if role is not None and role not in used:
                mapped[col] = role
                used.add(role)
        # Hidden metadata rows can mention codes and rates without containing an item table.
        if not used.intersection(_NUMERIC_ROLES) and not used.intersection({"pos", "parent_pos"}):
            continue
        if ("name" in used or "code" in used) and len(mapped) > len(best_map):
            best_map, best_row, best_texts = mapped, r_idx, dict(row)
    return best_map, best_row, best_texts


def _row_address(block: DomainBlock, row_idx: int) -> dict[str, Any] | None:
    table = block.table or {}
    row_addrs = table.get("row_addresses")
    if isinstance(row_addrs, Mapping):
        cand = row_addrs.get(row_idx)
        if isinstance(cand, Mapping):
            return dict(cand)
    for cell in table.get("cells") or ():
        if int(cell.get("row", -1)) == row_idx and isinstance(cell.get("address"), Mapping):
            return dict(cell["address"])
    return dict(block.address) if isinstance(block.address, Mapping) else None


def _cell_four_state(
    row: Mapping[int, str],
    rev_map: Mapping[str, int],
    role: str,
) -> tuple[str | None, str, str | None]:
    col = rev_map.get(role)
    if col is None or col not in row:
        return None, "absent", None
    raw = str(row[col]).strip()
    if raw == "":
        return None, "empty", None
    if role in _NUMERIC_ROLES:
        parsed = parse_four_state_decimal(raw)
        if parsed.state == "empty_string":
            return None, "empty", None
        if parsed.state == "gap":
            return None, "gap", parsed.gap_reason or "invalid_decimal"
        if parsed.state == "zero":
            return raw, "zero", None
        return raw, "present", None
    return raw, "present", None


def _build_columns(
    header_map: Mapping[int, str], header_texts: Mapping[int, str], table_id: str
) -> list[dict[str, Any]]:
    cols: list[dict[str, Any]] = []
    for col in sorted(set(header_map) | set(header_texts)):
        role = header_map.get(col)
        cols.append(
            {
                "col_key": role or f"col_{col}",
                "col_index": col,
                "col_number": str(col + 1),
                "header_text": header_texts.get(col, ""),
                "role": role,
                "value_type": "decimal" if role in _NUMERIC_ROLES else "text",
                "price_level": "base"
                if role in ("price_base", "total_base")
                else ("current" if role in ("price", "total") else "none"),
                "unit": None,
                "table_id": table_id,
            }
        )
    return cols


def _decimal_or_none(val: str | None) -> Decimal | None:
    if val is None:
        return None
    parsed = parse_four_state_decimal(val)
    return parsed.value if parsed.state in ("present", "zero") else None


def _build_smeta_item(
    est: dict[str, Any],
    block: DomainBlock,
    sheet_name: str,
    r_idx: int,
    row: Mapping[int, str],
    rev_map: Mapping[str, int],
    weights: Mapping[str, Any],
    unit_aliases: Mapping[str, Sequence[str]] | None,
    active_sec: tuple[str | None, str | None],
    addr: dict[str, Any] | None,
    gaps: list[dict[str, Any]],
) -> dict[str, Any] | None:
    vals: dict[str, str | None] = {}
    states: dict[str, str] = {}
    for role in _STATE_ROLES:
        v, st, gap_reason = _cell_four_state(row, rev_map, role)
        vals[role] = v
        states[role] = st
        if st == "gap":
            g = {
                "reason": f"smeta_ru_{gap_reason or 'invalid_decimal'}",
                "page": block.page,
                "block_id": block.block_id,
                "row_index": len(est["rows"]),
                "source_sheet_name": sheet_name,
                "message": f"Invalid numeric cell in column '{role}'",
                "address": addr,
            }
            gaps.append(g)
            est["gaps"].append(g)
    if all(states[k] in ("absent", "empty") for k in ("name", "code", "total", "total_base")):
        return None
    unit_raw = vals["unit"]
    u_base, u_mult, _ = normalize_unit(unit_raw, unit_aliases)
    nr_sp = {
        k: row[rev_map[k]]
        for k in ("fot_curr", "nr_amount", "sp_amount")
        if k in rev_map and row.get(rev_map[k], "") != ""
    }
    active_sec_id, active_sec_title = active_sec
    item: dict[str, Any] = {
        "row_index": len(est["rows"]),
        "row_type": "item",
        "section_id": active_sec_id,
        "section_title": active_sec_title,
        "heading_path": [active_sec_title] if active_sec_title else [],
        "source_position_number": vals["pos"],
        "code": vals["code"],
        "name": vals["name"] or "",
        "unit": unit_raw,
        "unit_base": u_base,
        "unit_multiplier": str(u_mult),
        "quantity": vals["qty"],
        "unit_price_base": vals["price_base"],
        "unit_price_curr": vals["price"],
        "total_price_base": vals["total_base"],
        "total_price_curr": vals["total"],
        "index_code": row.get(rev_map["index_code"]) if "index_code" in rev_map else None,
        "index_value": row.get(rev_map["index_value"]) if "index_value" in rev_map else None,
        "work_type_name": None,
        "is_deductible": is_deductible_label(weights, vals["name"] or "", _decimal_or_none(vals["total"])),
        "resources": [],
        "cell_states": states,
        "quality": None,
        "page": block.page,
        "row": r_idx,
        "source_location": f"sheet:{sheet_name}:row:{r_idx + 1}",
        "source_sheet_name": sheet_name,
        "address": addr,
    }
    if nr_sp:
        item["attributes"] = {"nr_sp": nr_sp}
    return item


def _extract_primary_sheet(
    block: DomainBlock,
    sheet_name: str,
    policy: SmetaRuSheetPolicy,
    weights: Mapping[str, Any],
    unit_aliases: Mapping[str, Sequence[str]] | None,
    ordinal: int,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    rows = table_rows(block.table or {}, include_hidden=True)
    header_map, header_row, header_texts = _find_header_row(rows, policy)
    if not header_map or header_row is None:
        return None, [
            {
                "reason": "smeta_ru_unresolved_header",
                "page": block.page,
                "block_id": block.block_id,
                "source_sheet_name": sheet_name,
                "address": block.address,
            }
        ]

    est = new_estimate(
        weights,
        ordinal,
        f"Smeta.ru ({sheet_name})",
        block.page,
        _row_address(block, header_row),
        0.95,
        source_sheet_name=sheet_name,
    )
    est["passport"]["source_format"] = "smeta_ru_structured"
    est["passport"]["analysis_track"] = "track2a_smeta_ru_structured"
    est["attributes"] = {"smeta_ru_sheets": [sheet_name], "source_visibility": block.visibility}
    est["columns"] = _build_columns(header_map, header_texts, f"smeta:{block.block_id}")

    rev_map = {role: col for col, role in header_map.items()}
    gaps: list[dict[str, Any]] = []
    sec_by_title: dict[str, str] = {}
    active_sec: tuple[str | None, str | None] = (None, None)

    for r_idx, row in rows:
        if r_idx <= header_row:
            continue
        addr = _row_address(block, r_idx)
        sec_col = rev_map.get("section")
        if sec_col is not None and row.get(sec_col, "").strip():
            s_title = row[sec_col].strip()
            if s_title not in sec_by_title:
                sec_id = f"sec_{len(est['sections']) + 1}"
                sec_by_title[s_title] = sec_id
                est["sections"].append(
                    {
                        "section_id": sec_id,
                        "parent_id": None,
                        "position": len(est["sections"]) + 1,
                        "title": s_title,
                        "number": None,
                        "depth": 1,
                        "heading_path": [s_title],
                        "start_row": len(est["rows"]),
                        "end_row": None,
                        "declared_subtotal": None,
                        "computed_subtotal": None,
                        "source_sheet_name": sheet_name,
                        "address": addr,
                    }
                )
            active_sec = (sec_by_title[s_title], s_title)
        item = _build_smeta_item(
            est, block, sheet_name, r_idx, row, rev_map, weights, unit_aliases, active_sec, addr, gaps
        )
        if item is not None:
            est["rows"].append(item)
            est["items"].append(item)

    est["rows_extracted"] = len(est["items"])
    est["rows_expected"] = len(est["items"]) if not gaps else None
    return est, gaps


def _extract_resource_sheet(
    block: DomainBlock,
    sheet_name: str,
    policy: SmetaRuSheetPolicy,
    weights: Mapping[str, Any],
    unit_aliases: Mapping[str, Sequence[str]] | None,
) -> tuple[list[tuple[str | None, dict[str, Any]]], list[dict[str, Any]]]:
    rows = table_rows(block.table or {}, include_hidden=True)
    header_map, header_row, _ = _find_header_row(rows, policy)
    if not header_map or header_row is None:
        return [], [
            {
                "reason": "smeta_ru_unresolved_resource_header",
                "page": block.page,
                "block_id": block.block_id,
                "source_sheet_name": sheet_name,
                "address": block.address,
            }
        ]
    rev_map = {role: col for col, role in header_map.items()}
    out: list[tuple[str | None, dict[str, Any]]] = []
    gaps: list[dict[str, Any]] = []
    for r_idx, row in rows:
        if r_idx <= header_row:
            continue
        addr = _row_address(block, r_idx)
        vals: dict[str, str | None] = {}
        states: dict[str, str] = {}
        for role in _STATE_ROLES:
            v, st, reason = _cell_four_state(row, rev_map, role)
            vals[role] = v
            states[role] = st
            if st == "gap":
                gaps.append(
                    {
                        "reason": f"smeta_ru_{reason or 'invalid_decimal'}",
                        "page": block.page,
                        "block_id": block.block_id,
                        "source_sheet_name": sheet_name,
                        "address": addr,
                    }
                )
        if all(states[k] in ("absent", "empty") for k in ("name", "code", "total", "total_base")):
            continue
        parent_col = rev_map.get("parent_pos")
        parent_key = (
            row[parent_col].strip() if (parent_col is not None and row.get(parent_col, "").strip()) else vals["pos"]
        )
        unit_raw = vals["unit"]
        u_base, u_mult, _ = normalize_unit(unit_raw, unit_aliases)
        res_type_col = rev_map.get("resource_type")
        res_hint = row.get(res_type_col, "") if res_type_col is not None else ""
        res = {
            "resource_type": classify_resource_type(weights, f"{res_hint} {vals['code'] or ''} {vals['name'] or ''}"),
            "is_deductible": is_deductible_label(weights, vals["name"] or "", _decimal_or_none(vals["total"])),
            "code": vals["code"],
            "name": vals["name"] or "",
            "unit": unit_raw,
            "unit_base": u_base,
            "unit_multiplier": str(u_mult),
            "quantity": vals["qty"],
            "price_base": vals["price_base"],
            "price_curr": vals["price"],
            "total_base": vals["total_base"],
            "total_curr": vals["total"],
            "index_code": row.get(rev_map["index_code"]) if "index_code" in rev_map else None,
            "index_value": row.get(rev_map["index_value"]) if "index_value" in rev_map else None,
            "transport_cost": None,
            "zsr_cost": None,
            "source_location": f"sheet:{sheet_name}:row:{r_idx + 1}",
            "source_sheet_name": sheet_name,
            "address": addr,
            "attributes": {"cell_states": states, "parent_pos": parent_key},
        }
        out.append((parent_key, res))
    return out, gaps


def _link_resources_to_estimates(
    estimates: list[dict[str, Any]],
    linked_resources: Sequence[tuple[str | None, dict[str, Any]]],
) -> list[dict[str, Any]]:
    items_by_pos: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    items_by_code: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    for est in estimates:
        for it in est["items"]:
            if it.get("source_position_number"):
                items_by_pos.setdefault(str(it["source_position_number"]).strip(), (est, it))
            if it.get("code"):
                items_by_code.setdefault(norm_text(str(it["code"])), (est, it))
    orphans: list[dict[str, Any]] = []
    for parent_key, res in linked_resources:
        hit = items_by_pos.get(parent_key.strip()) if parent_key else None
        if hit is None and res.get("code"):
            hit = items_by_code.get(norm_text(str(res["code"])))
        if hit is None:
            orphans.append(res)
            continue
        est, target = hit
        target.setdefault("resources", []).append(res)
        sheet = res.get("source_sheet_name")
        if sheet and isinstance(est.get("attributes"), dict):
            sheets = est["attributes"].setdefault("smeta_ru_sheets", [])
            if sheet not in sheets:
                sheets.append(sheet)
    return orphans


def extract_smeta_ru_structured(
    blocks: Sequence[DomainBlock],
    weights: Mapping[str, Any],
    unit_aliases: Mapping[str, Sequence[str]] | None = None,
    *,
    start_ordinal: int = 1,
) -> SmetaRuExtractionResult:
    """Extract all hidden/visible Smeta.ru structured sheets directly from `document.blocks`."""
    policy = SmetaRuSheetPolicy.from_weights(weights)
    estimates: list[dict[str, Any]] = []
    linked_resources: list[tuple[str | None, dict[str, Any]]] = []
    gaps: list[dict[str, Any]] = []
    consumed: set[str] = set()

    for b in blocks:
        sheet_raw = b.metadata.get("sheet_name") if isinstance(b.metadata, Mapping) else None
        if not sheet_raw or not is_smeta_ru_structured_sheet(weights, str(sheet_raw)) or not b.table:
            continue
        sheet_name = str(sheet_raw)
        consumed.add(b.block_id)
        low_sheet = norm_text(sheet_name)
        if low_sheet in policy.primary_sheets:
            est, est_gaps = _extract_primary_sheet(
                b, sheet_name, policy, weights, unit_aliases, start_ordinal + len(estimates)
            )
            gaps.extend(est_gaps)
            if est is not None:
                estimates.append(est)
        elif low_sheet in policy.resource_sheets:
            res_list, res_gaps = _extract_resource_sheet(b, sheet_name, policy, weights, unit_aliases)
            gaps.extend(res_gaps)
            linked_resources.extend(res_list)

    orphans = _link_resources_to_estimates(estimates, linked_resources)
    return SmetaRuExtractionResult(
        estimates=tuple(estimates),
        orphan_resources=tuple(orphans),
        gaps=tuple(gaps),
        consumed_block_ids=frozenset(consumed),
    )
