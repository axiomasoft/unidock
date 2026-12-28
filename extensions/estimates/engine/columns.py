"""Header role mapping (Aho-Corasick), structural/math column inference, and column builders."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
from functools import lru_cache
from typing import Any

from adapters.extensions.base import AgentResolver, DomainEscalationRequest
from adapters.extensions.lexers import AhoCorasickMatcher, norm_text
from adapters.extensions.linear_head import LinearMultiClassHead
from adapters.extensions.structural import (
    column_type_signature,
    discover_arithmetic_triples,
    signature_similarity,
)

from extensions.estimates.engine.cell_parsers import (
    parse_multiplier,
    parseMultiplier,
    split_quantity_and_unit,
    split_two_story_cell,
    splitQuantityAndUnit,
    splitTwoStoryCell,
)
from extensions.estimates.engine.header_tree import build_header_tree
from extensions.estimates.verification import (
    VerificationDiagnostic,
    inspect_bim_rim_column_swap,
    inspect_mds_81_35_column_swap,
)

__all__ = [
    "COST_BREAKDOWN_ROLES",
    "KS3_ROLE_MAP",
    "NR_SP_ROLE_MAP",
    "ROLE_VALUE_META",
    "build_column_definitions",
    "map_by_structure_and_math",
    "map_header_row",
    "match_column_role",
    "parseMultiplier",
    "parse_multiplier",
    "resolve_table",
    "splitQuantityAndUnit",
    "splitTwoStoryCell",
    "split_quantity_and_unit",
    "split_two_story_cell",
]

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


class _RoleTokenIndex:
    """Aho-Corasick compiled role matcher replacing repeated inner-loop normalization."""

    def __init__(self, pairs: tuple[tuple[str, tuple[str, ...]], ...]) -> None:
        self._pat_to_role: dict[str, tuple[str, int]] = {}
        order = 0
        for role, toks in pairs:
            for tok in toks:
                nt = norm_text(tok)
                if nt and nt not in self._pat_to_role:
                    self._pat_to_role[nt] = (role, order)
                order += 1
        self._matcher = AhoCorasickMatcher(tuple(self._pat_to_role), casefold=False)

    def match(self, text: str) -> str | None:
        low = norm_text(text)
        if not low:
            return None
        best_role: str | None = None
        best_len = 0
        best_order = 10**9
        for span in self._matcher.find_all(low):
            info = self._pat_to_role.get(span.text)
            if info is None:
                continue
            role, order = info
            tok_len = span.end - span.start
            if tok_len > best_len or (tok_len == best_len and order < best_order):
                best_role = role
                best_len = tok_len
                best_order = order
        return best_role


@lru_cache(maxsize=32)
def _compile_role_index(pairs: tuple[tuple[str, tuple[str, ...]], ...]) -> _RoleTokenIndex:
    return _RoleTokenIndex(pairs)


def _get_role_index(role_tokens: Mapping[str, Sequence[str]]) -> _RoleTokenIndex:
    key = tuple((str(role), tuple(str(t) for t in toks)) for role, toks in role_tokens.items())
    return _compile_role_index(key)


def match_column_role(text: str, role_tokens: Mapping[str, Sequence[str]]) -> str | None:
    return _get_role_index(role_tokens).match(text)


def map_header_row(
    rows: Sequence[tuple[int, Mapping[int, str]]],
    role_tokens: Mapping[str, Sequence[str]],
    col_head: LinearMultiClassHead,
    conf_threshold: float,
) -> tuple[dict[int, str], int | None, dict[int, str], float]:
    role_index = _get_role_index(role_tokens)
    trained = col_head.is_trained()
    best: tuple[dict[int, str], int | None, dict[int, str], float] = ({}, None, {}, 0.0)
    for r, row in rows:
        mapped: dict[int, str] = {}
        used_roles: set[str] = set()
        for col, text in row.items():
            role = role_index.match(text)
            if role is not None and role not in used_roles:
                mapped[col] = role
                used_roles.add(role)
                continue
            if trained:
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
        defs.append(
            {
                "col_key": col_key,
                "col_index": col,
                "col_number": str(col + 1),
                "header_text": header_texts.get(col, ""),
                "role": role,
                "value_type": val_type,
                "price_level": price_level,
                "unit": None,
                "table_id": table_id,
            }
        )
    return defs, custom_keys


def _map_header_from_tree(
    table: Mapping[str, Any],
    role_tokens: Mapping[str, Sequence[str]],
) -> tuple[dict[int, str], int | None, dict[int, str], float]:
    has_spans = any(
        int(cell.get("colspan", 1)) > 1 or int(cell.get("rowspan", 1)) > 1 for cell in (table.get("cells") or ())
    )
    if not has_spans:
        return {}, None, {}, 0.0
    tree = build_header_tree(table)
    tree_labels = tree.labels_by_col()
    if not tree_labels:
        return {}, None, {}, 0.0
    role_index = _get_role_index(role_tokens)
    used_roles: set[str] = set()
    tree_map: dict[int, str] = {}
    for col, composite in tree_labels.items():
        role = role_index.match(composite)
        if role is not None and role not in used_roles:
            tree_map[col] = role
            used_roles.add(role)
    if len(tree_map) >= 3 and "name" in used_roles:
        hdr_row = max(tree.header_row_indices) if tree.header_row_indices else None
        return tree_map, hdr_row, tree_labels, min(1.0, len(tree_map) / 5.0)
    return {}, None, {}, 0.0


def _apply_column_disambiguation(
    weights: Mapping[str, Any],
    rows: Sequence[tuple[int, Mapping[int, str]]],
    header_map: Mapping[int, str],
    header_texts: Mapping[int, str],
    header_row: int | None,
) -> tuple[dict[int, str], str | None, list[VerificationDiagnostic]]:
    verif_policy: Mapping[str, Any] = weights.get("verification_policy") or {}
    line_tol = Decimal(str(verif_policy.get("line_rounding_tolerance_rub", "0.02")))
    skip_rows = (header_row,) if header_row is not None else ()
    resolved_map, detected_mode, swap_diags = inspect_bim_rim_column_swap(
        rows,
        header_map,
        header_texts,
        weights.get("bim_rim_disambiguation") or {},
        skip_rows=skip_rows,
        tolerance=line_tol,
    )
    resolved_map, mds_swapped, mds_diags = inspect_mds_81_35_column_swap(
        rows,
        resolved_map,
        header_texts,
        weights.get("mds_81_35_disambiguation") or {},
        skip_rows=skip_rows,
        tolerance=line_tol,
    )
    if mds_swapped or mds_diags:
        swap_diags.extend(mds_diags)
    return resolved_map, detected_mode, swap_diags


def _resolve_via_agent_escalation(
    block: Any,
    logical_page: int,
    rows: Sequence[tuple[int, Mapping[int, str]]],
    body_sig: tuple[str, ...],
    inferred_conf: float,
    allowed_roles: frozenset[str],
    agent_resolver: AgentResolver | None,
    escalations: list[DomainEscalationRequest],
    gaps: list[dict[str, Any]],
) -> tuple[dict[int, str], float] | None:
    esc = DomainEscalationRequest(
        target_id=f"table:{logical_page}:{block.block_id}",
        reason="low_confidence_table_mapping",
        page=logical_page,
        block_id=block.block_id,
        confidence=inferred_conf,
        payload={"signature": list(body_sig), "rows_preview": rows[:3]},
        address=block.address,
    )
    escalations.append(esc)
    resolved = agent_resolver(esc) if agent_resolver is not None else None
    ncols = int(block.table.get("cols", 0))
    narrowed_map: dict[int, str] = {}
    if resolved and isinstance(resolved.get("column_map"), dict):
        for k, v in resolved["column_map"].items():
            ks, vs = str(k), str(v)
            if ks.isdigit() and int(ks) < ncols and vs in allowed_roles:
                narrowed_map[int(ks)] = vs
    if not narrowed_map:
        gaps.append(
            {
                "reason": "unresolved_table_header",
                "page": logical_page,
                "block_id": block.block_id,
                "confidence": round(inferred_conf, 4),
                "address": block.address,
            }
        )
        return None
    try:
        raw_conf = float(resolved.get("confidence", 0.0)) if isinstance(resolved, dict) else 0.0
    except (TypeError, ValueError):
        raw_conf = 0.0
    return narrowed_map, max(0.0, min(1.0, raw_conf))


def resolve_table(
    weights: Mapping[str, Any],
    block: Any,
    logical_page: int,
    rows: Sequence[tuple[int, Mapping[int, str]]],
    active_header: tuple[dict[int, str], tuple[str, ...], dict[int, str]] | None,
    col_head: LinearMultiClassHead,
    agent_resolver: AgentResolver | None,
    escalations: list[DomainEscalationRequest],
    gaps: list[dict[str, Any]],
) -> (
    tuple[
        dict[int, str],
        int | None,
        dict[int, str],
        list[dict[str, Any]],
        float,
        bool,
        list[VerificationDiagnostic],
        str | None,
        tuple[dict[int, str], tuple[str, ...], dict[int, str]] | None,
    ]
    | None
):
    conf_threshold = float(weights.get("confidence_threshold", 0.6))
    sig_threshold = float(weights.get("signature_similarity_threshold", 0.75))
    tolerance = Decimal(str(weights.get("arithmetic_tolerance", "0.01")))
    role_tokens = weights["column_role_tokens"]

    header_map, header_row, header_texts, conf = map_header_row(rows, role_tokens, col_head, conf_threshold)
    if not header_map:
        header_map, header_row, header_texts, conf = _map_header_from_tree(block.table, role_tokens)

    body_sig = column_type_signature(block.table, skip_rows=(header_row,) if header_row is not None else ())
    table_id = f"p{logical_page}:{block.block_id}"

    if header_map:
        header_map, detected_mode, swap_diags = _apply_column_disambiguation(
            weights, rows, header_map, header_texts, header_row
        )
        col_defs, custom_keys = build_column_definitions(block.table, header_map, header_texts, table_id)
        return (
            header_map,
            header_row,
            custom_keys,
            col_defs,
            conf,
            False,
            swap_diags,
            detected_mode,
            (header_map, body_sig, custom_keys),
        )

    if active_header is not None and signature_similarity(active_header[1], body_sig) >= sig_threshold:
        sim = signature_similarity(active_header[1], body_sig)
        return active_header[0], None, active_header[2], [], sim, True, [], None, active_header

    inferred, inferred_conf = map_by_structure_and_math(rows, body_sig, tolerance)
    if inferred and inferred_conf >= conf_threshold:
        col_defs, custom_keys = build_column_definitions(block.table, inferred, {}, table_id)
        return inferred, None, custom_keys, col_defs, inferred_conf, False, [], None, (inferred, body_sig, custom_keys)

    escalated = _resolve_via_agent_escalation(
        block,
        logical_page,
        rows,
        body_sig,
        inferred_conf,
        frozenset(role_tokens.keys()),
        agent_resolver,
        escalations,
        gaps,
    )
    if escalated is None:
        return None
    header_map, conf = escalated
    col_defs, custom_keys = build_column_definitions(block.table, header_map, {}, table_id)
    return header_map, None, custom_keys, col_defs, conf, False, [], None, (header_map, body_sig, custom_keys)
