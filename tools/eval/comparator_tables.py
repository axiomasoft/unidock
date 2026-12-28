"""Table, block-matching, and numeric veto helpers for `tools.eval.comparator`."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from adapters.common.alignment import box_iou
from tools.eval.comparator_checks import (
    check_state_tetrad,
    detect_silent_swaps,
    effective_scale_factor,
    norm_decimal,
    norm_text,
)


def _texts_equal(expected: str, actual: str, *, critical: bool) -> bool:
    if critical:
        d_exp, d_act = norm_decimal(expected), norm_decimal(actual)
        if d_exp is not None and d_act is not None:
            return d_exp == d_act
        return " ".join(expected.split()) == " ".join(actual.split())
    return norm_text(expected) == norm_text(actual)


def _table_signature(table: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    if not table:
        return []
    return sorted(
        table.get("cells", []),
        key=lambda c: (int(c["row"]), int(c["col"])),
    )


def check_numeric_veto(
    exp_item: Mapping[str, Any],
    act_item: Mapping[str, Any],
    exp_mods: list[Mapping[str, Any]],
    act_mods: list[Mapping[str, Any]],
    *,
    location: dict[str, Any],
    veto: dict[str, list[dict[str, Any]]],
) -> bool:
    """Apply exact decimal, scale-normalized, and author-error checks. Returns True if mismatch."""
    e_txt = str(exp_item.get("text", ""))
    a_txt = str(act_item.get("text", ""))
    is_author_err = bool(exp_item.get("author_error_in_source", False))

    # State-tetrad check runs regardless of numeric parsing.
    tetrad_err = check_state_tetrad(exp_item, act_item, location=location)
    if tetrad_err is not None:
        veto["state_tetrad_exact_match"].append(tetrad_err)
        return True

    d_exp = norm_decimal(e_txt)
    d_act = norm_decimal(a_txt)
    e_scale = effective_scale_factor(exp_item, exp_mods)
    a_scale = effective_scale_factor(act_item, act_mods)

    if d_exp is not None and d_act is not None:
        if d_exp != d_act:
            if is_author_err:
                veto["author_error_faithfulness"].append(
                    {
                        "veto": "author_error_faithfulness",
                        **location,
                        "expected_authored": e_txt,
                        "actual": a_txt,
                    }
                )
            else:
                veto["key_bound_exact_decimal"].append(
                    {
                        "veto": "key_bound_exact_decimal",
                        **location,
                        "expected": e_txt,
                        "actual": a_txt,
                    }
                )
            return True
        if (d_exp * e_scale) != (d_act * a_scale):
            veto["scale_normalized_exact_decimal"].append(
                {
                    "veto": "scale_normalized_exact_decimal",
                    **location,
                    "expected_scaled": format(d_exp * e_scale, "f"),
                    "actual_scaled": format(d_act * a_scale, "f"),
                }
            )
            return True
        return False

    if " ".join(e_txt.split()) != " ".join(a_txt.split()):
        key = "author_error_faithfulness" if is_author_err else "key_bound_exact_decimal"
        veto[key].append({"veto": key, **location, "expected": e_txt, "actual": a_txt})
        return True
    if e_scale != a_scale and e_scale != Decimal("1"):
        veto["scale_normalized_exact_decimal"].append(
            {
                "veto": "scale_normalized_exact_decimal",
                **location,
                "expected_scale": format(e_scale, "f"),
                "actual_scale": format(a_scale, "f"),
            }
        )
        return True
    return False


def _index_table_cells(
    cells: list[dict[str, Any]],
    *,
    page_no: int,
    block_id: str,
) -> tuple[dict[tuple[int, int], Mapping[str, Any]] | None, dict[str, Any] | None]:
    cell_map: dict[tuple[int, int], Mapping[str, Any]] = {}
    for c in cells:
        coord = (int(c["row"]), int(c["col"]))
        if coord in cell_map:
            return None, {
                "page": page_no,
                "block_id": block_id,
                "coord": list(coord),
                "reason": "duplicate_cell_coord",
            }
        cell_map[coord] = c
    return cell_map, None


def compare_table(
    page_no: int,
    block_id: str,
    exp_table: Mapping[str, Any] | None,
    act_table: Mapping[str, Any] | None,
    exp_mods: list[Mapping[str, Any]],
    act_mods: list[Mapping[str, Any]],
    veto: dict[str, list[dict[str, Any]]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], float]:
    """Compare expected and actual table cells with topology, swap, and numeric veto checks."""
    if not exp_table and not act_table:
        return [], [], [], 1.0
    topo_diffs: list[dict[str, Any]] = []
    crit_diffs: list[dict[str, Any]] = []
    gray_diffs: list[dict[str, Any]] = []

    exp_map, exp_dup = _index_table_cells(_table_signature(exp_table), page_no=page_no, block_id=block_id)
    if exp_dup is not None or exp_map is None:
        if exp_dup is not None:
            topo_diffs.append(exp_dup)
        return topo_diffs, crit_diffs, gray_diffs, 0.0
    act_map, act_dup = _index_table_cells(_table_signature(act_table), page_no=page_no, block_id=block_id)
    if act_dup is not None or act_map is None:
        if act_dup is not None:
            topo_diffs.append(act_dup)
        return topo_diffs, crit_diffs, gray_diffs, 0.0
    if set(exp_map) != set(act_map):
        topo_diffs.append({"page": page_no, "block_id": block_id, "reason": "cell_coords_mismatch"})
        return topo_diffs, crit_diffs, gray_diffs, 0.0

    swaps = detect_silent_swaps(exp_table, act_table, page_no=page_no, block_id=block_id)
    if swaps:
        veto["silent_swap_detector"].extend(swaps)

    matched_top = 0
    for coord, ec in exp_map.items():
        ac = act_map[coord]
        e_span = (int(ec.get("rowspan", 1)), int(ec.get("colspan", 1)))
        a_span = (int(ac.get("rowspan", 1)), int(ac.get("colspan", 1)))
        if e_span != a_span:
            topo_diffs.append({"page": page_no, "block_id": block_id, "coord": list(coord), "reason": "span_mismatch"})
            continue
        matched_top += 1
        is_crit = bool(ec.get("critical", False)) or bool(ec.get("author_error_in_source", False))
        has_tetrad = ec.get("value_state") is not None or ac.get("value_state") is not None
        loc = {"page": page_no, "block_id": block_id, "coord": list(coord)}
        if is_crit:
            if check_numeric_veto(ec, ac, exp_mods, act_mods, location=loc, veto=veto):
                crit_diffs.append({**loc, "expected": ec.get("text", ""), "actual": ac.get("text", "")})
        else:
            if has_tetrad:
                t_err = check_state_tetrad(ec, ac, location=loc)
                if t_err is not None:
                    veto["state_tetrad_exact_match"].append(t_err)
                    crit_diffs.append({**loc, "expected": ec.get("text", ""), "actual": ac.get("text", "")})
                    continue
            if not _texts_equal(str(ec.get("text", "")), str(ac.get("text", "")), critical=False):
                gray_diffs.append(
                    {
                        "page": page_no,
                        "block_id": block_id,
                        "coord": list(coord),
                        "expected_role": "cell",
                        "actual_role": "cell",
                        "expected_text": str(ec.get("text", "")),
                        "actual_text": str(ac.get("text", "")),
                    }
                )
    grits_top = matched_top / len(exp_map) if exp_map else 1.0
    return topo_diffs, crit_diffs, gray_diffs, grits_top


def match_blocks(
    e_blocks: list[Mapping[str, Any]],
    a_blocks: list[Mapping[str, Any]],
    *,
    min_iou: float,
) -> tuple[list[tuple[float, int, int]], set[int], set[int]]:
    """Greedily match expected and actual blocks by bbox IoU with a small same-role tiebreaker."""
    pairs: list[tuple[float, float, int, int]] = []
    for ei, eb in enumerate(e_blocks):
        e_box = tuple(float(v) for v in eb["bbox"])
        for ai, ab in enumerate(a_blocks):
            a_box = tuple(float(v) for v in ab["bbox"])
            score = box_iou(e_box, a_box)
            if score >= min_iou:
                role_bonus = 0.01 if eb["role"] == ab["role"] else 0.0
                pairs.append((score + role_bonus, score, ei, ai))
    pairs.sort(key=lambda t: (-t[0], t[2], t[3]))
    used_e: set[int] = set()
    used_a: set[int] = set()
    matched_pairs: list[tuple[float, int, int]] = []
    for _, raw_iou, ei, ai in pairs:
        if ei in used_e or ai in used_a:
            continue
        used_e.add(ei)
        used_a.add(ai)
        matched_pairs.append((raw_iou, ei, ai))
    return matched_pairs, used_e, used_a
