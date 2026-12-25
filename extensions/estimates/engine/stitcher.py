"""Deterministic row stitcher for multi-page / split estimates (zero regex imports).

Inspired by Agelto's `EstimateStitcher.php`:
- deduplicates exact repeated item records (keeping the first occurrence);
- stitches split items across page boundaries (precursor without numeric values at the
  end of page P paired with an orphan numeric row at the start of page P + 1 or matching
  non-empty code), preserving all contributing `address/1` anchors in `source_addresses`;
- leaves unmatched orphan numeric rows untouched as explicit gaps (fail-closed);
- maintains monotonic `row_index` across `rows[]`, keeps `items[]` synchronized, and
  updates `rows_extracted`.
"""

from __future__ import annotations

from typing import Any

from adapters.extensions.structural import parse_decimal_exact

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


def _has_value(row: dict[str, Any], field: str) -> bool:
    val = row.get(field)
    if val is None:
        return False
    return str(val).strip() != ""


def _has_numeric_payload(row: dict[str, Any]) -> bool:
    for field in _NUMERIC_ROLES:
        val = row.get(field)
        if val is not None and parse_decimal_exact(str(val)) is not None:
            return True
    return False


def _is_split_precursor(row: dict[str, Any]) -> bool:
    if row.get("row_type", "item") != "item":
        return False
    has_identity = _has_value(row, "name") or _has_value(row, "code")
    return has_identity and not _has_numeric_payload(row)


def _is_orphan_continuation(row: dict[str, Any]) -> bool:
    if row.get("row_type", "item") != "item":
        return False
    if not _has_numeric_payload(row):
        return False
    # True orphan: empty/missing name, OR continuation text with no position number and no code.
    no_name = not _has_value(row, "name")
    cont_without_id = not _has_value(row, "source_position_number") and not _has_value(row, "code")
    return no_name or (cont_without_id and not _has_value(row, "unit"))


def _can_merge(precursor: dict[str, Any], orphan: dict[str, Any]) -> bool:
    p_code = str(precursor.get("code") or "").strip()
    o_code = str(orphan.get("code") or "").strip()
    if p_code and o_code and p_code == o_code:
        return True
    # Only merge across consecutive logical pages when orphan lacks a conflicting code/pos.
    if o_code and p_code and o_code != p_code:
        return False
    p_page = precursor.get("page")
    o_page = orphan.get("page")
    return isinstance(p_page, int) and isinstance(o_page, int) and o_page == p_page + 1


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


def _merge_pair(precursor: dict[str, Any], orphan: dict[str, Any]) -> None:
    p_name = str(precursor.get("name") or "").strip()
    o_name = str(orphan.get("name") or "").strip()
    if o_name and o_name != p_name:
        precursor["name"] = f"{p_name} {o_name}".strip()

    for field in ("unit", "unit_base", "unit_multiplier", "index_code", "index_value", "work_type_name", *_NUMERIC_ROLES):
        if not _has_value(precursor, field) and _has_value(orphan, field):
            precursor[field] = orphan[field]

    if not precursor.get("code") and orphan.get("code"):
        precursor["code"] = orphan["code"]
    if not precursor.get("source_position_number") and orphan.get("source_position_number"):
        precursor["source_position_number"] = orphan["source_position_number"]

    # Merge cell_states so adopted numeric/unit fields reflect the orphan half's exact state.
    p_states = dict(precursor.get("cell_states") or {})
    o_states = dict(orphan.get("cell_states") or {})
    if p_states or o_states:
        for field, state_key in _ROLE_TO_STATE_KEY.items():
            if p_states.get(state_key) in (None, "absent", "empty") and state_key in o_states:
                p_states[state_key] = o_states[state_key]
        precursor["cell_states"] = p_states

    # Merge attributes and extra_columns conservatively (keep precursor values when set).
    if orphan.get("attributes"):
        merged_attrs = dict(precursor.get("attributes") or {})
        for k, v in orphan["attributes"].items():
            if k not in merged_attrs:
                merged_attrs[k] = v
        precursor["attributes"] = merged_attrs
    if orphan.get("extra_columns"):
        merged_extra = dict(precursor.get("extra_columns") or {})
        for k, v in orphan["extra_columns"].items():
            if k not in merged_extra:
                merged_extra[k] = v
        precursor["extra_columns"] = merged_extra
    if orphan.get("resources"):
        precursor.setdefault("resources", []).extend(orphan["resources"])

    # Preserve provenance of ALL contributing halves (primary stays precursor.address).
    addresses: list[dict[str, Any]] = list(precursor.get("source_addresses") or [])
    if not addresses and isinstance(precursor.get("address"), dict):
        addresses.append(precursor["address"])
    for cand in (orphan.get("source_addresses") or ([orphan["address"]] if isinstance(orphan.get("address"), dict) else [])):
        if isinstance(cand, dict) and cand not in addresses:
            addresses.append(cand)
    if addresses:
        precursor["source_addresses"] = addresses

    p_loc = precursor.get("source_location")
    o_loc = orphan.get("source_location")
    if p_loc and o_loc and o_loc not in str(p_loc):
        precursor["source_location"] = f"{p_loc}+{o_loc}"
    elif o_loc and not p_loc:
        precursor["source_location"] = o_loc


def _check_section_title_mismatches(rows: list[dict[str, Any]]) -> list[int]:
    mismatches: list[int] = []
    active_section: str | None = None
    active_subsection: str | None = None
    for row in rows:
        rtype = row.get("row_type", "item")
        name = str(row.get("name") or "").strip()
        if rtype == "section_header":
            active_section = name or None
            active_subsection = None
            continue
        if rtype == "subsection_header":
            active_subsection = name or None
            continue
        expected_title = active_subsection or active_section
        declared = row.get("section_title")
        if declared and expected_title and declared != expected_title and rtype == "item":
            mismatches.append(int(row["row_index"]))
    return mismatches


def stitch_estimate(est: dict[str, Any]) -> dict[str, Any]:
    """Runs deterministic dedup, split-row stitching, and re-indexing on an estimate dict."""
    raw_rows: list[dict[str, Any]] = list(est.get("rows") or [])
    gaps: list[dict[str, Any]] = list(est.setdefault("gaps", []))

    seen_sigs: set[tuple[Any, ...]] = set()
    kept: list[dict[str, Any]] = []
    dropped_duplicates: list[int] = []
    for row in raw_rows:
        sig = _dedup_signature(row)
        if sig is not None:
            if sig in seen_sigs:
                dropped_duplicates.append(int(row.get("row_index", len(kept))))
                continue
            seen_sigs.add(sig)
        kept.append(row)

    # Identify split precursor -> orphan continuation matches across page breaks.
    merged_indices: set[int] = set()
    merged_split_rows: list[dict[str, Any]] = []
    for i, row in enumerate(kept):
        if i in merged_indices or not _is_split_precursor(row):
            continue
        # Only stitch with the next item row after a page break (avoid jumping across sections/items).
        for j in range(i + 1, len(kept)):
            cand = kept[j]
            rtype = cand.get("row_type", "item")
            if rtype in ("section_header", "subsection_header", "subtotal", "summary_row"):
                break
            if rtype != "item":
                continue
            if j in merged_indices:
                continue
            if _is_orphan_continuation(cand) and _can_merge(row, cand):
                _merge_pair(row, cand)
                merged_indices.add(j)
                merged_split_rows.append({
                    "precursor_page": row.get("page"),
                    "continuation_page": cand.get("page"),
                    "code": row.get("code"),
                    "name": row.get("name"),
                    "reason": "merged_split_orphan",
                })
            break

    final_rows = [row for idx, row in enumerate(kept) if idx not in merged_indices]
    final_items: list[dict[str, Any]] = []
    unmatched_incomplete: list[dict[str, Any]] = []

    for new_idx, row in enumerate(final_rows):
        row["row_index"] = new_idx
        if row.get("row_type", "item") == "item":
            final_items.append(row)
            if not _has_value(row, "name") and not _has_value(row, "code") and _has_numeric_payload(row):
                unmatched_incomplete.append({
                    "row_index": new_idx,
                    "page": row.get("page"),
                    "reason": "orphan_numbers_unmatched",
                    "total_price_curr": row.get("total_price_curr"),
                })
                gaps.append({
                    "reason": "orphan_numbers_unmatched",
                    "page": row.get("page"),
                    "row_index": new_idx,
                    "message": "Numeric row without name or code did not match a split precursor.",
                    "address": row.get("address"),
                })

    est["rows"] = final_rows
    est["items"] = final_items
    est["rows_extracted"] = len(final_items)
    est["gaps"] = gaps

    report = {
        "dropped_duplicates": dropped_duplicates,
        "merged_split_rows": merged_split_rows,
        "unmatched_incomplete": unmatched_incomplete,
        "section_title_mismatches": _check_section_title_mismatches(final_rows),
    }
    est["stitch_report"] = report
    return report
