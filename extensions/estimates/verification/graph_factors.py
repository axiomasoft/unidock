"""VAT catalog constants, node builders, and section/VAT factor helpers for `graph_compiler`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from adapters.extensions.structural import parse_decimal_exact
from adapters.ocr.verifier import (
    MathFactor,
    MathNode,
    default_address,
    ensure_address,
)

from extensions.estimates.verification.models import ZERO, norm_text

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


@dataclass(frozen=True)
class _GraphCompileConfig:
    est_id: str
    scale_unit: int
    rounding_mode: str
    sum_policy: str
    decimals: int
    incl_tokens: tuple[str, ...]


def _node_addr(raw_addr: Any, est_id: str, node_id: str, page: int, row: int) -> dict[str, Any]:
    if isinstance(raw_addr, Mapping):
        return ensure_address(raw_addr, fallback_part=est_id, fallback_ref=node_id, page=page, row=row)
    return default_address(est_id, node_id, page=page, row=row)


def _fmt_dec(val: Decimal | None) -> str | None:
    if val is None or not val.is_finite():
        return None
    text = format(val, "f")
    return "0" if text == "-0" else text


def _make_node(
    cfg: _GraphCompileConfig,
    *,
    node_id: str,
    address: dict[str, Any],
    val: Decimal,
    raw_lexeme: str,
    decimals: int,
    row_index: int,
    page: int,
    role: str,
    allow_negative: bool = True,
) -> MathNode:
    return MathNode(
        node_id=node_id,
        address=address,
        state="zero" if val == ZERO else "present",
        observed_value=_fmt_dec(val),
        raw_lexeme=raw_lexeme,
        decimals=decimals,
        rounding_mode=cfg.rounding_mode,
        upper_bound="1000000000000000",
        allow_negative=allow_negative,
        row_index=row_index,
        page=page,
        role=role,
    )


def is_inclusive_vat_label(label: str, tokens: Sequence[str] = DEFAULT_INCLUSIVE_VAT_TOKENS) -> bool:
    low = norm_text(label)
    return any(norm_text(tok) in low for tok in tokens if tok)


def _compile_section_factors(
    cfg: _GraphCompileConfig,
    sections: Sequence[Mapping[str, Any]],
    sec_item_ids: Mapping[str, list[str]],
    sec_item_signs: Mapping[str, list[int]],
    nodes: list[MathNode],
    factors: list[MathFactor],
) -> None:
    children_by_parent: dict[str, list[str]] = {}
    for sec in sections:
        sid = str(sec.get("section_id", ""))
        pid = sec.get("parent_id")
        if isinstance(pid, str) and pid:
            children_by_parent.setdefault(pid, []).append(sid)

    memo: dict[str, tuple[tuple[str, ...], tuple[int, ...]]] = {}

    def _collect_sec(sid: str, active: set[str]) -> tuple[tuple[str, ...], tuple[int, ...]]:
        if sid in memo:
            return memo[sid]
        if sid in active:
            return (), ()
        active.add(sid)
        ids = list(sec_item_ids.get(sid, ()))
        sgns = list(sec_item_signs.get(sid, ()))
        for child in children_by_parent.get(sid, ()):
            c_ids, c_sgns = _collect_sec(child, active)
            ids.extend(c_ids)
            sgns.extend(c_sgns)
        active.remove(sid)
        res = (tuple(ids), tuple(sgns))
        memo[sid] = res
        return res

    for s_idx, sec in enumerate(sections):
        sec_id = str(sec.get("section_id", f"sec_{s_idx}"))
        decl_raw = sec.get("declared_subtotal")
        decl_dec = parse_decimal_exact(str(decl_raw)) if decl_raw is not None else None
        ids, sgns = _collect_sec(sec_id, set())
        if decl_dec is not None and ids:
            sn_id = f"sec_{sec_id}_subtotal"
            sn_addr = _node_addr(sec.get("address"), cfg.est_id, sn_id, 1, s_idx)
            nodes.append(
                _make_node(
                    cfg,
                    node_id=sn_id,
                    address=sn_addr,
                    val=decl_dec,
                    raw_lexeme=str(decl_raw),
                    decimals=cfg.decimals,
                    row_index=s_idx,
                    page=1,
                    role="subtotal",
                )
            )
            factors.append(
                MathFactor(
                    factor_id=f"sec_{sec_id}_sum",
                    kind="sum",
                    inputs=ids,
                    signs=sgns,
                    output=sn_id,
                    decimals=cfg.decimals,
                    rounding_mode=cfg.rounding_mode,
                    sum_policy=cfg.sum_policy,
                    scale_unit=cfg.scale_unit,
                    addresses=(sn_addr,),
                )
            )


def _append_vat_ratio_factor(
    cfg: _GraphCompileConfig,
    vat_node_info: tuple[str, dict[str, Any], str] | None,
    resolved_vat_rate: str | None,
    grand_node_id: str | None,
    base_id: str | None,
    factors: list[MathFactor],
) -> None:
    if vat_node_info is None or resolved_vat_rate is None:
        return
    vn_id, vn_addr, vn_label = vat_node_info
    inclusive = is_inclusive_vat_label(vn_label, cfg.incl_tokens)
    if inclusive and grand_node_id is not None and resolved_vat_rate in INCLUSIVE_VAT_DENOMINATORS:
        factors.append(
            MathFactor(
                factor_id="vat_inclusive_ratio",
                kind="ratio_round",
                inputs=(grand_node_id,),
                output=vn_id,
                ratio=(int(resolved_vat_rate), INCLUSIVE_VAT_DENOMINATORS[resolved_vat_rate]),
                decimals=cfg.decimals,
                rounding_mode=cfg.rounding_mode,
                sum_policy=cfg.sum_policy,
                scale_unit=cfg.scale_unit,
                addresses=(vn_addr,),
            )
        )
    elif base_id is not None and resolved_vat_rate.isdigit():
        factors.append(
            MathFactor(
                factor_id="vat_exclusive_ratio",
                kind="ratio_round",
                inputs=(base_id,),
                output=vn_id,
                ratio=(int(resolved_vat_rate), 100),
                decimals=cfg.decimals,
                rounding_mode=cfg.rounding_mode,
                sum_policy=cfg.sum_policy,
                scale_unit=cfg.scale_unit,
                addresses=(vn_addr,),
            )
        )
