"""Estimate row stitcher powered by 18-state Linear-Chain CRF + FSM and Decimal TableVision Gate.

Zero regex imports: all lexicons come from external `model.json`.
- Deduplicates exact repeated item records (`DUP_CARRY_ROW`, keeping first occurrence).
- Isolates page carry-forward / brought-forward rows (`SUB_PAGE_CF` / `SUB_PAGE_BF`) so they
  are NEVER double-counted in `items[]` or sums, and verifies `CF == BF` with exact `Decimal`.
- Stitches split items (`B_ITEM` -> `I_ITEM_WRAP`) and detached resources (`B_ITEM` -> `I_RES_*`)
  across page boundaries while preserving ALL contributing `address/1` anchors in `source_addresses`.
- Never stitches across `missing_page_gap` barriers; unmatched orphans remain explicit gaps.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

from extensions.estimates.engine.page_reorder import reorder_auto, reorder_by_page_order
from extensions.estimates.engine.stitch_crf import (
    RESOURCE_STATE_TO_TYPE,
    RESOURCE_STATES,
    RowSequenceCrf,
    has_numeric_payload,
    has_value,
)
from extensions.estimates.engine.tablevision_gate import evaluate_tablevision_gate

__all__ = ["reorder_auto", "reorder_by_page_order", "stitch_estimate"]

_NUMERIC_ROLES = ("quantity", "unit_price_curr", "total_price_curr", "total_price_base", "unit_price_base")
_ROLE_TO_STATE_KEY = {
    "source_position_number": "pos",
    "code": "code",
    "name": "name",
    "unit": "unit",
    "quantity": "qty",
    "unit_price_base": "price_base",
    "unit_price_curr": "price",
    "total_price_base": "total_base",
    "total_price_curr": "total",
}


def _dedup_signature(row: dict[str, Any]) -> tuple[Any, ...] | None:
    if row.get("row_type", "item") != "item":
        return None
    return (
        row.get("page"),
        row.get("row"),
        str(row.get("source_position_number") or "").strip(),
        str(row.get("code") or "").strip(),
        str(row.get("name") or "").strip(),
        str(row.get("total_price_curr") or "").strip(),
    )


def _is_split_precursor(row: dict[str, Any]) -> bool:
    if row.get("row_type", "item") != "item":
        return False
    return (has_value(row, "name") or has_value(row, "code")) and not has_numeric_payload(row)


def _crosses_gap(p_page: Any, o_page: Any, gap_pairs: frozenset[tuple[int, int]]) -> bool:
    if not gap_pairs or not isinstance(p_page, int) or not isinstance(o_page, int):
        return False
    if (p_page, o_page) in gap_pairs:
        return True
    return any(p_page <= a and b <= o_page for a, b in gap_pairs)


def _can_merge(precursor: dict[str, Any], orphan: dict[str, Any], gap_pairs: frozenset[tuple[int, int]]) -> bool:
    if _crosses_gap(precursor.get("page"), orphan.get("page"), gap_pairs):
        return False
    p_code = str(precursor.get("code") or "").strip()
    o_code = str(orphan.get("code") or "").strip()
    if p_code and o_code:
        return p_code == o_code
    p_page = precursor.get("page")
    o_page = orphan.get("page")
    return isinstance(p_page, int) and isinstance(o_page, int) and o_page == p_page + 1


def _append_addresses(target: dict[str, Any], source: Mapping[str, Any]) -> None:
    addresses: list[dict[str, Any]] = list(target.get("source_addresses") or [])
    if not addresses and isinstance(target.get("address"), dict):
        addresses.append(target["address"])
    cands = source.get("source_addresses") or ([source["address"]] if isinstance(source.get("address"), dict) else [])
    for cand in cands:
        if isinstance(cand, dict) and cand not in addresses:
            addresses.append(cand)
    if addresses:
        target["source_addresses"] = addresses


def _merge_pair(precursor: dict[str, Any], orphan: dict[str, Any]) -> None:
    p_name = str(precursor.get("name") or "").strip()
    o_name = str(orphan.get("name") or "").strip()
    if o_name and o_name != p_name:
        precursor["name"] = f"{p_name} {o_name}".strip()
    for field in (
        "unit",
        "unit_base",
        "unit_multiplier",
        "index_code",
        "index_value",
        "work_type_name",
        *_NUMERIC_ROLES,
    ):
        if not has_value(precursor, field) and has_value(orphan, field):
            precursor[field] = orphan[field]
    if not precursor.get("code") and orphan.get("code"):
        precursor["code"] = orphan["code"]
    if not precursor.get("source_position_number") and orphan.get("source_position_number"):
        precursor["source_position_number"] = orphan["source_position_number"]

    p_states = dict(precursor.get("cell_states") or {})
    o_states = dict(orphan.get("cell_states") or {})
    if p_states or o_states:
        for _field, state_key in _ROLE_TO_STATE_KEY.items():
            if p_states.get(state_key) in (None, "absent", "empty") and state_key in o_states:
                p_states[state_key] = o_states[state_key]
        precursor["cell_states"] = p_states

    for map_key in ("attributes", "extra_columns"):
        if orphan.get(map_key):
            merged_map = dict(precursor.get(map_key) or {})
            for k, v in orphan[map_key].items():
                if k not in merged_map:
                    merged_map[k] = v
            precursor[map_key] = merged_map
    if orphan.get("resources"):
        precursor.setdefault("resources", []).extend(orphan["resources"])

    _append_addresses(precursor, orphan)
    p_loc = precursor.get("source_location")
    o_loc = orphan.get("source_location")
    if p_loc and o_loc and o_loc not in str(p_loc):
        precursor["source_location"] = f"{p_loc}+{o_loc}"
    elif o_loc and not p_loc:
        precursor["source_location"] = o_loc


def _attach_resource_row(parent_item: dict[str, Any], res_row: Mapping[str, Any], state: str) -> None:
    res_obj = {
        "resource_type": RESOURCE_STATE_TO_TYPE.get(state, "other"),
        "is_deductible": (state == "I_RES_DEDUCT"),
        "code": res_row.get("code"),
        "name": str(res_row.get("name") or "").strip(),
        "unit": res_row.get("unit"),
        "quantity": res_row.get("quantity"),
        "price_base": res_row.get("unit_price_base"),
        "price_curr": res_row.get("unit_price_curr"),
        "total_base": res_row.get("total_price_base"),
        "total_curr": res_row.get("total_price_curr"),
        "index_code": res_row.get("index_code"),
        "index_value": res_row.get("index_value"),
        "source_location": res_row.get("source_location"),
        "attributes": {"fsm_state": state},
    }
    parent_item.setdefault("resources", []).append(res_obj)
    _append_addresses(parent_item, res_row)


def _check_section_title_mismatches(rows: list[dict[str, Any]]) -> list[int]:
    mismatches: list[int] = []
    active_section: str | None = None
    active_subsection: str | None = None
    for row in rows:
        rtype = row.get("row_type", "item")
        name = str(row.get("name") or "").strip()
        if rtype == "section_header":
            active_section, active_subsection = (name or None), None
            continue
        if rtype == "subsection_header":
            active_subsection = name or None
            continue
        expected_title = active_subsection or active_section
        declared = row.get("section_title")
        if declared and expected_title and declared != expected_title and rtype == "item":
            mismatches.append(int(row["row_index"]))
    return mismatches


def _find_duplicate_indices(raw_rows: Sequence[dict[str, Any]]) -> frozenset[int]:
    seen_sigs: set[tuple[Any, ...]] = set()
    dup_indices: set[int] = set()
    for idx, row in enumerate(raw_rows):
        sig = _dedup_signature(row)
        if sig is not None:
            if sig in seen_sigs:
                dup_indices.add(idx)
            else:
                seen_sigs.add(sig)
    return frozenset(dup_indices)


def _partition_cf_bf_and_kept(
    raw_rows: Sequence[dict[str, Any]],
    states: Sequence[str],
    gap_pairs: frozenset[tuple[int, int]],
) -> tuple[
    list[int], list[dict[str, Any]], list[dict[str, Any]], list[tuple[dict[str, Any], str]], list[dict[str, Any]]
]:
    dropped_duplicates: list[int] = []
    cf_bf_rows: list[dict[str, Any]] = []
    cf_by_page: dict[int, str] = {}
    bf_by_page: dict[int, str] = {}
    kept: list[tuple[dict[str, Any], str]] = []
    excluded_candidates: list[dict[str, Any]] = []

    for idx, (row, st) in enumerate(zip(raw_rows, states, strict=False)):
        if st == "DUP_CARRY_ROW":
            dropped_duplicates.append(int(row.get("row_index", idx)))
            excluded_candidates.append({**row, "reason": "dup_carry_row"})
            continue
        if st in ("SUB_PAGE_CF", "SUB_PAGE_BF"):
            amt, pg = row.get("total_price_curr"), row.get("page")
            cf_bf_rows.append({"kind": st, "page": pg, "name": row.get("name"), "amount": amt})
            if isinstance(pg, int) and amt is not None:
                (cf_by_page if st == "SUB_PAGE_CF" else bf_by_page)[pg] = str(amt)
            continue
        kept.append((row, st))

    cf_bf_pairs = [
        {"left_page": p_l, "right_page": p_l + 1, "carry_forward": cf_amt, "brought_forward": bf_by_page[p_l + 1]}
        for p_l, cf_amt in sorted(cf_by_page.items())
        if (p_l + 1) in bf_by_page and (p_l, p_l + 1) not in gap_pairs
    ]
    return dropped_duplicates, cf_bf_rows, cf_bf_pairs, kept, excluded_candidates


def _stitch_continuations_and_resources(
    kept: Sequence[tuple[dict[str, Any], str]],
    gap_pairs: frozenset[tuple[int, int]],
) -> tuple[set[int], list[dict[str, Any]], list[dict[str, Any]]]:
    merged_indices: set[int] = set()
    merged_split_rows: list[dict[str, Any]] = []
    attached_resources: list[dict[str, Any]] = []
    active_item_idx: int | None = None

    for i, (row, st) in enumerate(kept):
        if i in merged_indices:
            continue
        if st in ("B_SECTION", "B_SUBSECTION", "SUB_SECTION", "GRAND_TOTAL"):
            active_item_idx = None
            continue
        if st in RESOURCE_STATES:
            if active_item_idx is not None:
                parent_row = kept[active_item_idx][0]
                if not _crosses_gap(parent_row.get("page"), row.get("page"), gap_pairs):
                    _attach_resource_row(parent_row, row, st)
                    merged_indices.add(i)
                    attached_resources.append(
                        {
                            "parent_page": parent_row.get("page"),
                            "resource_page": row.get("page"),
                            "fsm_state": st,
                            "name": row.get("name"),
                        }
                    )
            continue
        if st == "I_ITEM_WRAP" and active_item_idx is not None:
            parent_row = kept[active_item_idx][0]
            if _is_split_precursor(parent_row) and _can_merge(parent_row, row, gap_pairs):
                _merge_pair(parent_row, row)
                merged_indices.add(i)
                merged_split_rows.append(
                    {
                        "precursor_page": parent_row.get("page"),
                        "continuation_page": row.get("page"),
                        "code": parent_row.get("code"),
                        "name": parent_row.get("name"),
                        "reason": "merged_split_orphan",
                    }
                )
                continue
        if st == "B_ITEM":
            active_item_idx = i
    return merged_indices, merged_split_rows, attached_resources


def _collect_final_items_and_orphans(
    final_rows: list[dict[str, Any]],
    excluded_candidates: list[dict[str, Any]],
    gaps: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    final_items: list[dict[str, Any]] = []
    unmatched_incomplete: list[dict[str, Any]] = []
    for new_idx, row in enumerate(final_rows):
        row["row_index"] = new_idx
        if row.get("row_type", "item") != "item":
            continue
        final_items.append(row)
        if not has_value(row, "name") and not has_value(row, "code") and has_numeric_payload(row):
            unmatched_incomplete.append(
                {
                    "row_index": new_idx,
                    "page": row.get("page"),
                    "reason": "orphan_numbers_unmatched",
                    "total_price_curr": row.get("total_price_curr"),
                }
            )
            excluded_candidates.append({**row, "row_index": new_idx, "reason": "orphan_numbers_unmatched"})
            gaps.append(
                {
                    "reason": "orphan_numbers_unmatched",
                    "page": row.get("page"),
                    "row_index": new_idx,
                    "message": "Numeric row without name or code did not match a split precursor.",
                    "address": row.get("address"),
                }
            )
    return final_items, unmatched_incomplete


def stitch_estimate(
    est: dict[str, Any],
    *,
    weights: Mapping[str, Any] | None = None,
    missing_page_gaps: Sequence[tuple[int, int]] = (),
    crf_model_path: Path | str | None = None,
    tolerance: Decimal = Decimal("0.02"),
) -> dict[str, Any]:
    """Run 18-state CRF+FSM row stitching, CF/BF checks, resource attachment, and TableVision Gate."""
    raw_rows: list[dict[str, Any]] = list(est.get("rows") or [])
    gaps: list[dict[str, Any]] = list(est.setdefault("gaps", []))
    gap_pairs = frozenset((int(a), int(b)) for a, b in missing_page_gaps)
    dup_indices = _find_duplicate_indices(raw_rows)

    crf = RowSequenceCrf(weights=weights, model_path=crf_model_path)
    states = crf.decode(raw_rows, dup_indices=dup_indices, missing_gap_pairs=gap_pairs)
    dropped_duplicates, cf_bf_rows, cf_bf_pairs, kept, excluded_candidates = _partition_cf_bf_and_kept(
        raw_rows, states, gap_pairs
    )
    merged_indices, merged_split_rows, attached_resources = _stitch_continuations_and_resources(kept, gap_pairs)

    final_rows = [row for idx, (row, _) in enumerate(kept) if idx not in merged_indices]
    final_items, unmatched_incomplete = _collect_final_items_and_orphans(final_rows, excluded_candidates, gaps)
    est["rows"] = final_rows
    est["items"] = final_items
    est["rows_extracted"] = len(final_items)
    est["gaps"] = gaps

    tv_gate = evaluate_tablevision_gate(
        est,
        cf_bf_pairs=cf_bf_pairs,
        orphan_gaps=unmatched_incomplete,
        missing_page_gaps=missing_page_gaps,
        excluded_candidates=excluded_candidates,
        tolerance=tolerance,
    )
    report = {
        "backend": crf.backend,
        "dropped_duplicates": dropped_duplicates,
        "merged_split_rows": merged_split_rows,
        "attached_resources": attached_resources,
        "cf_bf_rows": cf_bf_rows,
        "unmatched_incomplete": unmatched_incomplete,
        "section_title_mismatches": _check_section_title_mismatches(final_rows),
        "fsm_state_counts": dict(Counter(states)),
        "tablevision_gate": tv_gate,
    }
    est["stitch_report"] = report
    return report
