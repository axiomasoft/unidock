"""Compiles estimate items, sections, totals, and 425-FZ VAT catalog into `math-graph/1`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from adapters.extensions.structural import parse_decimal_exact
from adapters.ocr.verifier import (
    MathFactor,
    MathGraph,
    MathNode,
    PageSubtotal,
    RatioEntry,
    SequenceGroup,
    default_address,
)

from extensions.estimates.verification.graph_factors import (
    DEFAULT_INCLUSIVE_VAT_TOKENS,
    DEFAULT_VAT_RATIO_CATALOG,
    INCLUSIVE_VAT_DENOMINATORS,
    _append_vat_ratio_factor,
    _compile_section_factors,
    _fmt_dec,
    _GraphCompileConfig,
    _make_node,
    _node_addr,
    is_inclusive_vat_label,
)
from extensions.estimates.verification.models import (
    ZERO,
    collect_equipment_addon,
    collect_item_factors,
    total_amount_raw,
)


def _compile_single_item(
    cfg: _GraphCompileConfig,
    pos: int,
    it: Mapping[str, Any],
    nodes: list[MathNode],
    factors: list[MathFactor],
    item_total_ids: list[str],
    item_signs: list[int],
    sec_item_ids: dict[str, list[str]],
    sec_item_signs: dict[str, list[int]],
    ordinals: list[int],
) -> None:
    ridx = it.get("row_index", it.get("row", pos))
    row_num = int(ridx) if isinstance(ridx, int) else pos
    raw_page = it.get("page")
    page = int(raw_page) if isinstance(raw_page, int) and raw_page >= 1 else 1
    ord_val = it.get("position") or it.get("ordinal")
    if isinstance(ord_val, int):
        ordinals.append(ord_val)

    addr_raw = it.get("address")
    qty_raw = it.get("quantity") if it.get("quantity") is not None else it.get("qty")
    price_raw = it.get("unit_price_curr") if it.get("unit_price_curr") is not None else it.get("price")
    total_raw = it.get("total_price_curr") if it.get("total_price_curr") is not None else it.get("total")
    qty_dec = parse_decimal_exact(str(qty_raw)) if qty_raw is not None else None
    price_dec = parse_decimal_exact(str(price_raw)) if price_raw is not None else None
    total_dec = parse_decimal_exact(str(total_raw)) if total_raw is not None else None

    t_id = f"item_{row_num}_total"
    t_addr = _node_addr(addr_raw, cfg.est_id, t_id, page, row_num)
    if total_dec is not None:
        nodes.append(
            _make_node(
                cfg,
                node_id=t_id,
                address=t_addr,
                val=total_dec,
                raw_lexeme=str(total_raw),
                decimals=cfg.decimals,
                row_index=row_num,
                page=page,
                role="item_total",
            )
        )
        item_total_ids.append(t_id)
        sign = -1 if (bool(it.get("is_deductible", False)) and total_dec > ZERO) else 1
        item_signs.append(sign)
        sec_id = it.get("section_id")
        if isinstance(sec_id, str) and sec_id:
            sec_item_ids.setdefault(sec_id, []).append(t_id)
            sec_item_signs.setdefault(sec_id, []).append(sign)

    if qty_dec is None or price_dec is None or total_dec is None:
        return
    q_id, p_id = f"item_{row_num}_qty", f"item_{row_num}_price"
    nodes.append(
        _make_node(
            cfg,
            node_id=q_id,
            address=_node_addr(addr_raw, cfg.est_id, q_id, page, row_num),
            val=qty_dec,
            raw_lexeme=str(qty_raw),
            decimals=6,
            row_index=row_num,
            page=page,
            role="qty",
        )
    )
    nodes.append(
        _make_node(
            cfg,
            node_id=p_id,
            address=_node_addr(addr_raw, cfg.est_id, p_id, page, row_num),
            val=price_dec,
            raw_lexeme=str(price_raw),
            decimals=6,
            row_index=row_num,
            page=page,
            role="price",
        )
    )

    addon_dec = collect_equipment_addon(it)
    addon_id: str | None = None
    if addon_dec is not None:
        addon_id = f"item_{row_num}_addon"
        nodes.append(
            _make_node(
                cfg,
                node_id=addon_id,
                address=_node_addr(addr_raw, cfg.est_id, addon_id, page, row_num),
                val=addon_dec,
                raw_lexeme=str(addon_dec),
                decimals=cfg.decimals,
                row_index=row_num,
                page=page,
                role="addon",
                allow_negative=False,
            )
        )

    const_factors = tuple(format(v, "f") for v in collect_item_factors(it))
    if it.get("total_price_base") is None or it.get("index_value") is None:
        factors.append(
            MathFactor(
                factor_id=f"row_{row_num}_prod",
                kind="dual_prod_round" if const_factors else "prod_round",
                inputs=(q_id, p_id),
                output=t_id,
                const_factors=const_factors,
                addon_node=addon_id,
                decimals=cfg.decimals,
                rounding_mode=cfg.rounding_mode,
                sum_policy=cfg.sum_policy,
                scale_unit=cfg.scale_unit,
                addresses=(t_addr,),
            )
        )


def _compile_item_factors(
    cfg: _GraphCompileConfig,
    items: Sequence[Mapping[str, Any]],
    nodes: list[MathNode],
    factors: list[MathFactor],
) -> tuple[list[str], list[int], dict[str, list[str]], dict[str, list[int]], list[int]]:
    item_total_ids: list[str] = []
    item_signs: list[int] = []
    sec_item_ids: dict[str, list[str]] = {}
    sec_item_signs: dict[str, list[int]] = {}
    ordinals: list[int] = []
    for pos, it in enumerate(items):
        if it.get("row_type", "item") != "item":
            continue
        _compile_single_item(
            cfg, pos, it, nodes, factors, item_total_ids, item_signs, sec_item_ids, sec_item_signs, ordinals
        )
    return item_total_ids, item_signs, sec_item_ids, sec_item_signs, ordinals


def _compile_total_and_vat_factors(
    cfg: _GraphCompileConfig,
    totals: Sequence[Mapping[str, Any]],
    item_total_ids: Sequence[str],
    item_signs: Sequence[int],
    resolved_vat_rate: str | None,
    nodes: list[MathNode],
    factors: list[MathFactor],
) -> tuple[str | None, list[PageSubtotal]]:
    subtotal_node_id: str | None = None
    subtotal_comp_node_id: str | None = None
    grand_node_id: str | None = None
    vat_node_info: tuple[str, dict[str, Any], str] | None = None
    page_subtotals: list[PageSubtotal] = []

    for t_idx, node in enumerate(totals):
        kind = str(node.get("kind", ""))
        raw_val = total_amount_raw(node)
        val = parse_decimal_exact(str(raw_val)) if raw_val is not None else None
        if val is None:
            continue
        tn_id = f"tot_{t_idx}_{kind or 'other'}"
        raw_page = node.get("page")
        page = int(raw_page) if isinstance(raw_page, int) and raw_page >= 1 else 1
        tn_addr = _node_addr(node.get("address"), cfg.est_id, tn_id, page, t_idx)
        nodes.append(
            _make_node(
                cfg,
                node_id=tn_id,
                address=tn_addr,
                val=val,
                raw_lexeme=str(raw_val),
                decimals=cfg.decimals,
                row_index=t_idx,
                page=page,
                role="grand_total" if kind == "grand_total" else "total",
            )
        )
        if kind == "subtotal_no_vat":
            subtotal_node_id = tn_id
        elif kind == "subtotal_with_compensation":
            subtotal_comp_node_id = tn_id
        elif kind == "grand_total":
            grand_node_id = tn_id
        elif kind == "vat":
            vat_node_info = (tn_id, tn_addr, str(node.get("label", "")))
        elif kind == "page_subtotal":
            page_subtotals.append(PageSubtotal(page=page, node_id=tn_id, value=_fmt_dec(val) or "0"))

    target_sum_id = subtotal_node_id or (
        grand_node_id if vat_node_info is None and subtotal_comp_node_id is None else None
    )
    if target_sum_id is not None and item_total_ids:
        target_addr = next(
            (n.address for n in nodes if n.node_id == target_sum_id), default_address(cfg.est_id, target_sum_id)
        )
        factors.append(
            MathFactor(
                factor_id="grand_items_sum",
                kind="sum",
                inputs=tuple(item_total_ids),
                signs=tuple(item_signs),
                output=target_sum_id,
                decimals=cfg.decimals,
                rounding_mode=cfg.rounding_mode,
                sum_policy=cfg.sum_policy,
                scale_unit=cfg.scale_unit,
                addresses=(target_addr,),
            )
        )
    _append_vat_ratio_factor(
        cfg, vat_node_info, resolved_vat_rate, grand_node_id, subtotal_comp_node_id or subtotal_node_id, factors
    )
    return target_sum_id, page_subtotals


def compile_estimate_to_math_graph(
    estimate: Mapping[str, Any],
    *,
    policy: Mapping[str, Any] | None = None,
    whole_ruble: bool = False,
    tax_regime: str | None = None,
    resolved_vat_rate: str | None = None,
) -> MathGraph:
    """Compile an estimate dict into a neutral `math-graph/1` representation."""
    _ = tax_regime
    raw_cfg = policy or {}
    est_id = str(estimate.get("estimate_id", "est_1"))
    passport: Mapping[str, Any] = estimate.get("passport") or {}
    scale_unit = max(1, int(passport.get("unit_scale_rub") or estimate.get("unit_scale_rub") or 1))
    rounding_mode = str(raw_cfg.get("rounding_mode", "half_up"))
    if rounding_mode not in ("half_up", "half_even"):
        rounding_mode = "half_up"
    sum_policy = str(raw_cfg.get("sum_policy", "A"))
    if sum_policy not in ("A", "B"):
        sum_policy = "A"
    cfg = _GraphCompileConfig(
        est_id=est_id,
        scale_unit=scale_unit,
        rounding_mode=rounding_mode,
        sum_policy=sum_policy,
        decimals=0 if whole_ruble else 2,
        incl_tokens=tuple(str(t) for t in raw_cfg.get("inclusive_vat_tokens", DEFAULT_INCLUSIVE_VAT_TOKENS)),
    )

    raw_catalog = raw_cfg.get("vat_ratio_catalog", DEFAULT_VAT_RATIO_CATALOG)
    ratio_catalog = tuple(
        RatioEntry(str(r["catalog_id"]), int(r["num"]), int(r["den"]), str(r["kind"]))
        for r in raw_catalog
        if isinstance(r, Mapping) and int(r.get("den", 0)) > 0
    )

    nodes: list[MathNode] = []
    factors: list[MathFactor] = []
    item_total_ids, item_signs, sec_item_ids, sec_item_signs, ordinals = _compile_item_factors(
        cfg, estimate.get("items", ()), nodes, factors
    )
    _compile_section_factors(cfg, estimate.get("sections", ()), sec_item_ids, sec_item_signs, nodes, factors)
    target_sum_id, page_subtotals = _compile_total_and_vat_factors(
        cfg, estimate.get("totals", ()), item_total_ids, item_signs, resolved_vat_rate, nodes, factors
    )

    seq_groups = (
        (SequenceGroup(group_id=f"{est_id}_items", ordinals=tuple(ordinals), total_node=target_sum_id),)
        if len(ordinals) >= 2
        else ()
    )
    return MathGraph(
        graph_id=est_id,
        nodes=tuple(nodes),
        factors=tuple(factors),
        scale_unit=cfg.scale_unit,
        default_rounding_mode=cfg.rounding_mode,
        default_decimals=cfg.decimals,
        default_sum_policy=cfg.sum_policy,
        ratio_catalog=ratio_catalog,
        sequence_groups=seq_groups,
        page_subtotals=tuple(page_subtotals),
    )


__all__ = [
    "DEFAULT_INCLUSIVE_VAT_TOKENS",
    "DEFAULT_VAT_RATIO_CATALOG",
    "INCLUSIVE_VAT_DENOMINATORS",
    "_GraphCompileConfig",
    "_append_vat_ratio_factor",
    "_compile_item_factors",
    "_compile_section_factors",
    "_compile_single_item",
    "_compile_total_and_vat_factors",
    "_fmt_dec",
    "_make_node",
    "_node_addr",
    "compile_estimate_to_math_graph",
    "is_inclusive_vat_label",
]
