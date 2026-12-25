"""Compiles estimate items, sections, totals, and 425-FZ VAT catalog into `math-graph/1`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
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
    ensure_address,
)

from extensions.estimates.verification.models import ZERO, norm_text, total_amount_raw

DEFAULT_VAT_RATIO_CATALOG: tuple[dict[str, Any], ...] = (
    {"catalog_id": "vat_22_excl", "num": 22, "den": 100, "kind": "exclusive"},
    {"catalog_id": "vat_20_excl", "num": 20, "den": 100, "kind": "exclusive"},
    {"catalog_id": "vat_10_excl", "num": 10, "den": 100, "kind": "exclusive"},
    {"catalog_id": "vat_7_excl", "num": 7, "den": 100, "kind": "exclusive"},
    {"catalog_id": "vat_5_excl", "num": 5, "den": 100, "kind": "exclusive"},
    {"catalog_id": "vat_0_excl", "num": 0, "den": 100, "kind": "exclusive"},
    {"catalog_id": "vat_22_incl", "num": 22, "den": 122, "kind": "inclusive"},
    {"catalog_id": "vat_20_incl", "num": 20, "den": 120, "kind": "inclusive"},
    {"catalog_id": "vat_10_incl", "num": 10, "den": 110, "kind": "inclusive"},
    {"catalog_id": "vat_7_incl", "num": 7, "den": 107, "kind": "inclusive"},
    {"catalog_id": "vat_5_incl", "num": 5, "den": 105, "kind": "inclusive"},
)

DEFAULT_INCLUSIVE_VAT_TOKENS: tuple[str, ...] = (
    "в т.ч. ндс",
    "в том числе ндс",
    "включая ндс",
)

INCLUSIVE_VAT_DENOMINATORS: Mapping[str, int] = {
    "22": 122,
    "20": 120,
    "10": 110,
    "7": 107,
    "5": 105,
}


def _node_addr(raw_addr: Any, est_id: str, node_id: str, page: int, row: int) -> dict[str, Any]:
    if isinstance(raw_addr, Mapping):
        return ensure_address(raw_addr, fallback_part=est_id, fallback_ref=node_id, page=page, row=row)
    return default_address(est_id, node_id, page=page, row=row)


def _fmt_dec(val: Decimal | None) -> str | None:
    if val is None or not val.is_finite():
        return None
    text = format(val, "f")
    return "0" if text == "-0" else text


def _collect_item_factors(item: Mapping[str, Any]) -> tuple[str, ...]:
    factors: list[str] = []
    attrs = item.get("attributes")
    if isinstance(attrs, Mapping):
        for mod in attrs.get("modifiers", ()):
            if isinstance(mod, Mapping) and mod.get("value") is not None:
                val = parse_decimal_exact(str(mod["value"]))
                if val is not None:
                    factors.append(format(val, "f"))
    return tuple(factors)


def _collect_equipment_addon(item: Mapping[str, Any]) -> Decimal | None:
    attrs = item.get("attributes")
    if not isinstance(attrs, Mapping):
        return None
    t_raw = attrs.get("equipment_transport_cost")
    z_raw = attrs.get("equipment_zsr_cost")
    if t_raw is None and z_raw is None:
        return None
    t_val = parse_decimal_exact(str(t_raw)) if t_raw is not None else ZERO
    z_val = parse_decimal_exact(str(z_raw)) if z_raw is not None else ZERO
    return (t_val or ZERO) + (z_val or ZERO)


def is_inclusive_vat_label(label: str, tokens: Sequence[str] = DEFAULT_INCLUSIVE_VAT_TOKENS) -> bool:
    low = norm_text(label)
    return any(norm_text(tok) in low for tok in tokens if tok)


def compile_estimate_to_math_graph(
    estimate: Mapping[str, Any],
    *,
    policy: Mapping[str, Any] | None = None,
    whole_ruble: bool = False,
    tax_regime: str | None = None,
    resolved_vat_rate: str | None = None,
) -> MathGraph:
    """Compile an estimate dict into a neutral `math-graph/1` representation."""
    cfg = policy or {}
    est_id = str(estimate.get("estimate_id", "est_1"))
    passport: Mapping[str, Any] = estimate.get("passport") or {}
    scale_unit = max(1, int(passport.get("unit_scale_rub") or estimate.get("unit_scale_rub") or 1))
    rounding_mode = str(cfg.get("rounding_mode", "half_up"))
    if rounding_mode not in ("half_up", "half_even"):
        rounding_mode = "half_up"
    sum_policy = str(cfg.get("sum_policy", "A"))
    if sum_policy not in ("A", "B"):
        sum_policy = "A"
    decimals = 0 if whole_ruble else 2

    raw_catalog = cfg.get("vat_ratio_catalog", DEFAULT_VAT_RATIO_CATALOG)
    ratio_catalog = tuple(
        RatioEntry(str(r["catalog_id"]), int(r["num"]), int(r["den"]), str(r["kind"]))
        for r in raw_catalog
        if isinstance(r, Mapping) and int(r.get("den", 0)) > 0
    )
    incl_tokens = tuple(str(t) for t in cfg.get("inclusive_vat_tokens", DEFAULT_INCLUSIVE_VAT_TOKENS))

    items: Sequence[Mapping[str, Any]] = estimate.get("items", ())
    sections: Sequence[Mapping[str, Any]] = estimate.get("sections", ())
    totals: Sequence[Mapping[str, Any]] = estimate.get("totals", ())

    nodes: list[MathNode] = []
    factors: list[MathFactor] = []
    item_total_ids: list[str] = []
    item_signs: list[int] = []
    sec_item_ids: dict[str, list[str]] = {}
    sec_item_signs: dict[str, list[int]] = {}
    ordinals: list[int] = []
    page_subtotals: list[PageSubtotal] = []

    for pos, it in enumerate(items):
        if it.get("row_type", "item") != "item":
            continue
        ridx = it.get("row_index", it.get("row", pos))
        row_num = int(ridx) if isinstance(ridx, int) else pos
        page = int(it.get("page") or 1) if isinstance(it.get("page"), int) and int(it.get("page") or 1) >= 1 else 1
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
        is_deductible = bool(it.get("is_deductible", False))

        t_id = f"item_{row_num}_total"
        t_addr = _node_addr(addr_raw, est_id, t_id, page, row_num)
        if total_dec is not None:
            t_state = "zero" if total_dec == ZERO else "present"
            nodes.append(MathNode(
                node_id=t_id,
                address=t_addr,
                state=t_state,
                observed_value=_fmt_dec(total_dec),
                raw_lexeme=str(total_raw),
                decimals=decimals,
                rounding_mode=rounding_mode,
                upper_bound="1000000000000000",
                allow_negative=True,
                row_index=row_num,
                page=page,
                role="item_total",
            ))
            item_total_ids.append(t_id)
            sign = -1 if (is_deductible and total_dec > ZERO) else 1
            item_signs.append(sign)
            sec_id = it.get("section_id")
            if isinstance(sec_id, str) and sec_id:
                sec_item_ids.setdefault(sec_id, []).append(t_id)
                sec_item_signs.setdefault(sec_id, []).append(sign)

        if qty_dec is not None and price_dec is not None and total_dec is not None:
            q_id = f"item_{row_num}_qty"
            p_id = f"item_{row_num}_price"
            nodes.append(MathNode(
                node_id=q_id,
                address=_node_addr(addr_raw, est_id, q_id, page, row_num),
                state="zero" if qty_dec == ZERO else "present",
                observed_value=_fmt_dec(qty_dec),
                raw_lexeme=str(qty_raw),
                decimals=6,
                rounding_mode=rounding_mode,
                upper_bound="1000000000000000",
                allow_negative=True,
                row_index=row_num,
                page=page,
                role="qty",
            ))
            nodes.append(MathNode(
                node_id=p_id,
                address=_node_addr(addr_raw, est_id, p_id, page, row_num),
                state="zero" if price_dec == ZERO else "present",
                observed_value=_fmt_dec(price_dec),
                raw_lexeme=str(price_raw),
                decimals=6,
                rounding_mode=rounding_mode,
                upper_bound="1000000000000000",
                allow_negative=True,
                row_index=row_num,
                page=page,
                role="price",
            ))
            addon_dec = _collect_equipment_addon(it)
            addon_id: str | None = None
            if addon_dec is not None:
                addon_id = f"item_{row_num}_addon"
                nodes.append(MathNode(
                    node_id=addon_id,
                    address=_node_addr(addr_raw, est_id, addon_id, page, row_num),
                    state="zero" if addon_dec == ZERO else "present",
                    observed_value=_fmt_dec(addon_dec),
                    raw_lexeme=str(addon_dec),
                    decimals=decimals,
                    rounding_mode=rounding_mode,
                    upper_bound="1000000000000000",
                    allow_negative=False,
                    row_index=row_num,
                    page=page,
                    role="addon",
                ))
            const_factors = _collect_item_factors(it)
            # Only compile row product if it is not an indexed BIM override (handled in arithmetic check).
            if it.get("total_price_base") is None or it.get("index_value") is None:
                factors.append(MathFactor(
                    factor_id=f"row_{row_num}_prod",
                    kind="dual_prod_round" if const_factors else "prod_round",
                    inputs=(q_id, p_id),
                    output=t_id,
                    const_factors=const_factors,
                    addon_node=addon_id,
                    decimals=decimals,
                    rounding_mode=rounding_mode,
                    sum_policy=sum_policy,
                    scale_unit=scale_unit,
                    addresses=(t_addr,),
                ))

    # Section subtotals (Level 2 hierarchy).
    children_by_parent: dict[str, list[str]] = {}
    for sec in sections:
        sid = str(sec.get("section_id", ""))
        pid = sec.get("parent_id")
        if isinstance(pid, str) and pid:
            children_by_parent.setdefault(pid, []).append(sid)

    def _collect_sec(sid: str, seen: set[str]) -> tuple[list[str], list[int]]:
        if sid in seen:
            return [], []
        seen.add(sid)
        ids = list(sec_item_ids.get(sid, ()))
        sgns = list(sec_item_signs.get(sid, ()))
        for child in children_by_parent.get(sid, ()):
            c_ids, c_sgns = _collect_sec(child, seen)
            ids.extend(c_ids)
            sgns.extend(c_sgns)
        return ids, sgns

    for s_idx, sec in enumerate(sections):
        sec_id = str(sec.get("section_id", f"sec_{s_idx}"))
        decl_raw = sec.get("declared_subtotal")
        decl_dec = parse_decimal_exact(str(decl_raw)) if decl_raw is not None else None
        ids, sgns = _collect_sec(sec_id, set())
        if decl_dec is not None and ids:
            sn_id = f"sec_{sec_id}_subtotal"
            sn_addr = _node_addr(sec.get("address"), est_id, sn_id, 1, s_idx)
            nodes.append(MathNode(
                node_id=sn_id,
                address=sn_addr,
                state="zero" if decl_dec == ZERO else "present",
                observed_value=_fmt_dec(decl_dec),
                raw_lexeme=str(decl_raw),
                decimals=decimals,
                rounding_mode=rounding_mode,
                upper_bound="1000000000000000",
                allow_negative=True,
                row_index=s_idx,
                page=1,
                role="subtotal",
            ))
            factors.append(MathFactor(
                factor_id=f"sec_{sec_id}_sum",
                kind="sum",
                inputs=tuple(ids),
                signs=tuple(sgns),
                output=sn_id,
                decimals=decimals,
                rounding_mode=rounding_mode,
                sum_policy=sum_policy,
                scale_unit=scale_unit,
                addresses=(sn_addr,),
            ))

    # Authoritative totals and VAT ratio factors.
    subtotal_node_id: str | None = None
    subtotal_comp_node_id: str | None = None
    grand_node_id: str | None = None
    vat_node_info: tuple[str, dict[str, Any], str] | None = None

    for t_idx, node in enumerate(totals):
        kind = str(node.get("kind", ""))
        raw_val = total_amount_raw(node)
        val = parse_decimal_exact(str(raw_val)) if raw_val is not None else None
        if val is None:
            continue
        tn_id = f"tot_{t_idx}_{kind or 'other'}"
        page = int(node.get("page") or 1) if isinstance(node.get("page"), int) and int(node.get("page") or 1) >= 1 else 1
        tn_addr = _node_addr(node.get("address"), est_id, tn_id, page, t_idx)
        nodes.append(MathNode(
            node_id=tn_id,
            address=tn_addr,
            state="zero" if val == ZERO else "present",
            observed_value=_fmt_dec(val),
            raw_lexeme=str(raw_val),
            decimals=decimals,
            rounding_mode=rounding_mode,
            upper_bound="1000000000000000",
            allow_negative=True,
            row_index=t_idx,
            page=page,
            role="grand_total" if kind == "grand_total" else "total",
        ))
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

    target_sum_id = subtotal_node_id or (grand_node_id if vat_node_info is None and subtotal_comp_node_id is None else None)
    if target_sum_id is not None and item_total_ids:
        target_addr = next((n.address for n in nodes if n.node_id == target_sum_id), default_address(est_id, target_sum_id))
        factors.append(MathFactor(
            factor_id="grand_items_sum",
            kind="sum",
            inputs=tuple(item_total_ids),
            signs=tuple(item_signs),
            output=target_sum_id,
            decimals=decimals,
            rounding_mode=rounding_mode,
            sum_policy=sum_policy,
            scale_unit=scale_unit,
            addresses=(target_addr,),
        ))

    if vat_node_info is not None and resolved_vat_rate is not None:
        vn_id, vn_addr, vn_label = vat_node_info
        inclusive = is_inclusive_vat_label(vn_label, incl_tokens)
        base_id = subtotal_comp_node_id or subtotal_node_id
        if inclusive and grand_node_id is not None and resolved_vat_rate in INCLUSIVE_VAT_DENOMINATORS:
            factors.append(MathFactor(
                factor_id="vat_inclusive_ratio",
                kind="ratio_round",
                inputs=(grand_node_id,),
                output=vn_id,
                ratio=(int(resolved_vat_rate), INCLUSIVE_VAT_DENOMINATORS[resolved_vat_rate]),
                decimals=decimals,
                rounding_mode=rounding_mode,
                sum_policy=sum_policy,
                scale_unit=scale_unit,
                addresses=(vn_addr,),
            ))
        elif base_id is not None and resolved_vat_rate.isdigit():
            factors.append(MathFactor(
                factor_id="vat_exclusive_ratio",
                kind="ratio_round",
                inputs=(base_id,),
                output=vn_id,
                ratio=(int(resolved_vat_rate), 100),
                decimals=decimals,
                rounding_mode=rounding_mode,
                sum_policy=sum_policy,
                scale_unit=scale_unit,
                addresses=(vn_addr,),
            ))

    seq_groups = (
        (SequenceGroup(group_id=f"{est_id}_items", ordinals=tuple(ordinals), total_node=target_sum_id),)
        if len(ordinals) >= 2
        else ()
    )

    return MathGraph(
        graph_id=est_id,
        nodes=tuple(nodes),
        factors=tuple(factors),
        scale_unit=scale_unit,
        default_rounding_mode=rounding_mode,
        default_decimals=decimals,
        default_sum_policy=sum_policy,
        ratio_catalog=ratio_catalog,
        sequence_groups=seq_groups,
        page_subtotals=tuple(page_subtotals),
    )
