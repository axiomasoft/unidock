"""Reversible scan page reordering (`reorder_by_page_order` and `reorder_auto`, zero regex)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any


def _parse_pos_int(raw: Any) -> int | None:
    if raw is None:
        return None
    text = str(raw).strip()
    for prefix in ("поз.", "поз", "№"):
        if text.casefold().startswith(prefix):
            text = text[len(prefix) :].strip()
    if not text:
        return None
    digits: list[str] = []
    for ch in text:
        if ch.isascii() and ch.isdigit():
            digits.append(ch)
        elif digits and ch in (".", "/", "-"):
            break
        else:
            return None
    if not digits:
        return None
    val = int("".join(digits))
    return val if val >= 1 else None


def _original_page(rec: Mapping[str, Any]) -> int | None:
    attrs = rec.get("attributes")
    if isinstance(attrs, Mapping) and isinstance(attrs.get("physical_page"), int):
        return int(attrs["physical_page"])
    p = rec.get("page")
    return int(p) if isinstance(p, int) else None


def _collect_present_pages(est: Mapping[str, Any]) -> list[int]:
    pages: set[int] = set()
    for p in est.get("pages") or ():
        if isinstance(p, int):
            pages.add(p)
    for key in ("rows", "items", "totals", "gaps"):
        for rec in est.get(key) or ():
            if isinstance(rec, Mapping):
                p = _original_page(rec)
                if p is not None:
                    pages.add(p)
    return sorted(pages)


def _stable_sort_records(
    records: list[dict[str, Any]],
    rank_by_phys: Mapping[int, int],
    fallback_rank: int,
    *,
    update_page: bool = True,
) -> list[dict[str, Any]]:
    indexed = list(enumerate(records))
    indexed.sort(
        key=lambda pair: (
            rank_by_phys.get(phys, fallback_rank) if (phys := _original_page(pair[1])) is not None else fallback_rank,
            pair[0],
        )
    )
    out: list[dict[str, Any]] = []
    for _, rec in indexed:
        phys = _original_page(rec)
        if phys is not None:
            attrs = dict(rec.get("attributes") or {})
            attrs.setdefault("physical_page", phys)
            rec["attributes"] = attrs
            if update_page:
                rec["page"] = rank_by_phys[phys]
        out.append(rec)
    return out


def _recompute_section_bounds(
    sections: list[dict[str, Any]], rows: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    sec_rows: dict[str, list[int]] = {}
    for row in rows:
        sid = row.get("section_id")
        if isinstance(sid, str) and sid:
            sec_rows.setdefault(sid, []).append(int(row["row_index"]))
    for sec in sections:
        idxs = sec_rows.get(str(sec.get("section_id", "")))
        if idxs:
            sec["start_row"] = min(idxs)
            sec["end_row"] = max(idxs)
    sections.sort(key=lambda s: s["start_row"] if isinstance(s.get("start_row"), int) else 10**9)
    return sections


def reorder_by_page_order(
    est: dict[str, Any],
    page_order: Sequence[int],
    *,
    restitch: bool = False,
    weights: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Reorder estimate records by explicit physical page order without re-running OCR/VLM.

    Preserves original `address` and `source_addresses` completely intact and records
    reversible `physical_to_logical` / `logical_to_physical` mapping.
    """
    applied = [int(p) for p in page_order]
    if len(applied) != len(set(applied)):
        raise ValueError("duplicate_page_in_page_order")
    present = _collect_present_pages(est)
    missing = [p for p in present if p not in set(applied)]
    if missing:
        raise ValueError(f"page_order_missing_pages:{missing}")

    rank_by_phys = {phys: idx + 1 for idx, phys in enumerate(applied)}
    fallback_rank = len(applied) + 1
    rows = _stable_sort_records(list(est.get("rows") or ()), rank_by_phys, fallback_rank)
    for new_idx, row in enumerate(rows):
        row["row_index"] = new_idx
    items = [r for r in rows if r.get("row_type", "item") == "item"]
    if not rows and est.get("items"):
        items = _stable_sort_records(list(est["items"]), rank_by_phys, fallback_rank)
        for new_idx, it in enumerate(items):
            it["row_index"] = new_idx

    est["rows"] = rows
    est["items"] = items
    est["rows_extracted"] = len(items)
    est["totals"] = _stable_sort_records(list(est.get("totals") or ()), rank_by_phys, fallback_rank)
    est["gaps"] = _stable_sort_records(list(est.get("gaps") or ()), rank_by_phys, fallback_rank)
    est["sections"] = _recompute_section_bounds(list(est.get("sections") or ()), rows)
    est["pages"] = list(range(1, len(applied) + 1))
    est["start_page"] = 1 if applied else est.get("start_page", 1)
    est["source_page_start"] = min(applied) if applied else est.get("source_page_start")
    est["source_page_end"] = max(applied) if applied else est.get("source_page_end")

    reorder_meta = {
        "reordered": applied != present,
        "original_order": present,
        "applied_order": applied,
        "physical_to_logical": {str(phys): idx + 1 for idx, phys in enumerate(applied)},
        "logical_to_physical": {str(idx + 1): phys for idx, phys in enumerate(applied)},
    }
    est["attributes"] = {**dict(est.get("attributes") or {}), "page_reorder_map": reorder_meta}
    est["stitch_report"] = {**dict(est.get("stitch_report") or {}), "page_reorder": reorder_meta}

    if restitch:
        from extensions.estimates.engine.stitcher import stitch_estimate

        stitch_estimate(est, weights=weights)
    return reorder_meta


def reorder_auto(
    est: dict[str, Any],
    *,
    restitch: bool = False,
    weights: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Automatically infer scan page order from non-overlapping position-number ranges.

    Fails closed (returns `reordered=False`) if fewer than 2 numbered pages exist or any
    two pages have overlapping `[min_pos, max_pos]` intervals.
    """
    present = _collect_present_pages(est)
    if len(present) < 2:
        return {"reordered": False, "reason": "insufficient_pages", "applied_order": present}

    pos_by_page: dict[int, list[int]] = {}
    for rec in est.get("items") or est.get("rows") or ():
        if not isinstance(rec, Mapping) or rec.get("row_type", "item") != "item":
            continue
        phys = _original_page(rec)
        pnum = _parse_pos_int(rec.get("source_position_number"))
        if phys is not None and pnum is not None:
            pos_by_page.setdefault(phys, []).append(pnum)

    if len(pos_by_page) < 2:
        return {"reordered": False, "reason": "insufficient_numbered_pages", "applied_order": present}

    intervals = sorted((min(vals), max(vals), page) for page, vals in pos_by_page.items())
    for idx in range(len(intervals) - 1):
        _, cur_hi, p_a = intervals[idx]
        next_lo, _, p_b = intervals[idx + 1]
        if cur_hi >= next_lo:
            return {
                "reordered": False,
                "reason": "overlapping_position_ranges",
                "conflict_pages": [p_a, p_b],
                "applied_order": present,
            }

    numbered_order = [page for _, _, page in intervals]
    numbered_set = set(numbered_order)
    first_numbered_idx = min(present.index(p) for p in numbered_set)
    leading = [p for i, p in enumerate(present) if i < first_numbered_idx and p not in numbered_set]
    trailing = [p for i, p in enumerate(present) if i > first_numbered_idx and p not in numbered_set]
    new_order = [*leading, *numbered_order, *trailing]
    if new_order == present:
        return {"reordered": False, "reason": "already_ordered", "applied_order": present}
    return reorder_by_page_order(est, new_order, restitch=restitch, weights=weights)
