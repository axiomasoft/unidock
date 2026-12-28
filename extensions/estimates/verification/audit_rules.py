"""Cost coverage, NMCK, and 2026 regulatory audits (Orders 209/пр, 210/пр, 42/пр)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from adapters.extensions.structural import parse_decimal_exact

from extensions.estimates.verification.models import (
    ZERO,
    VerificationDiagnostic,
    norm_text,
    round_money,
    total_amount_raw,
)
from extensions.estimates.verification.rules_registry import VerificationPolicy


def _dec(raw: Any) -> Decimal | None:
    if raw is None:
        return None
    if isinstance(raw, Decimal):
        return raw
    return parse_decimal_exact(str(raw))


def _doc_date_str(estimate: Mapping[str, Any], passport: Mapping[str, Any]) -> str | None:
    for key in ("frsn_date", "document_date", "period_end"):
        val = passport.get(key) or estimate.get(key)
        if isinstance(val, str) and val.strip():
            s = val.strip()
            if len(s) >= 10 and s[4] == "-" and s[7] == "-":
                return s[:10]
            if len(s) >= 10 and s[2] == "." and s[5] == ".":
                return f"{s[6:10]}-{s[3:5]}-{s[0:2]}"
            return s
    return None


def verify_cost_coverage(
    items: Sequence[Mapping[str, Any]],
    totals: Sequence[Mapping[str, Any]],
    item_sum: Decimal,
    policy: VerificationPolicy,
) -> list[VerificationDiagnostic]:
    """Check priced-item coverage and ratio against declared subtotal_no_vat."""
    diags: list[VerificationDiagnostic] = []
    work_items = [it for it in items if it.get("row_type", "item") == "item"]
    if not work_items:
        return diags
    missing_price_count = sum(
        1
        for it in work_items
        if _dec(it.get("total_price_curr") if it.get("total_price_curr") is not None else it.get("total")) is None
    )
    if missing_price_count > 0:
        diags.append(
            VerificationDiagnostic(
                code="missing_prices",
                level=3,
                severity="info",
                message=f"Позиции без цены: {missing_price_count} из {len(work_items)}.",
                non_reaskable=True,
                expected=str(len(work_items)),
                actual=str(len(work_items) - missing_price_count),
            )
        )
    subtotal_dec: Decimal | None = None
    for node in totals:
        if node.get("kind") == "subtotal_no_vat":
            subtotal_dec = _dec(total_amount_raw(node))
            if subtotal_dec is not None:
                break
    if subtotal_dec is not None and subtotal_dec > ZERO:
        ratio = round_money(item_sum) / round_money(subtotal_dec)
        if ratio < policy.min_cost_coverage_ratio:
            pct = (ratio * Decimal("100")).quantize(Decimal("0.01"))
            diags.append(
                VerificationDiagnostic(
                    code="cost_coverage_incomplete",
                    level=3,
                    severity="warning",
                    message=f"Покрытие стоимости позициями составляет {pct}% от итога без НДС ({subtotal_dec}).",
                    non_reaskable=True,
                    expected=str(round_money(subtotal_dec)),
                    actual=str(round_money(item_sum)),
                    delta=str(round_money(subtotal_dec) - round_money(item_sum)),
                )
            )
    return diags


def verify_nmck(
    estimate: Mapping[str, Any],
    auth_total: str | None,
    policy: VerificationPolicy,
    *,
    nmck_limit: Decimal | str | None = None,
) -> list[VerificationDiagnostic]:
    """Verify authoritative grand total against NMCK ceiling and optional deflator index."""
    raw_passport = estimate.get("passport")
    passport = raw_passport if isinstance(raw_passport, Mapping) else {}
    raw_limit = (
        nmck_limit
        if nmck_limit is not None
        else (estimate.get("nmck_limit") if estimate.get("nmck_limit") is not None else passport.get("nmck_limit"))
    )
    limit = _dec(raw_limit)
    total = _dec(auth_total)
    if limit is None or total is None or limit <= ZERO:
        return []
    diags: list[VerificationDiagnostic] = []
    tot_r = round_money(total)
    lim_r = round_money(limit)
    delta = tot_r - lim_r
    if tot_r > lim_r:
        diags.append(
            VerificationDiagnostic(
                code="nmck_exceeded",
                level=4,
                severity="error",
                message=f"Превышение НМЦК: итог {tot_r} > лимит {lim_r} (Δ={delta}).",
                non_reaskable=True,
                expected=str(lim_r),
                actual=str(tot_r),
                delta=str(delta),
            )
        )
    elif abs(delta) / lim_r > policy.nmck_variance_ratio:
        diags.append(
            VerificationDiagnostic(
                code="nmck_variance_recorded",
                level=4,
                severity="info",
                message=f"Отклонение от НМЦК зафиксировано: итог {tot_r}, лимит {lim_r} (Δ={delta}).",
                non_reaskable=True,
                expected=str(lim_r),
                actual=str(tot_r),
                delta=str(delta),
            )
        )
    defl_raw = passport.get("nmck_deflator_index")
    base_raw = passport.get("nmck_base_amount")
    defl = _dec(defl_raw)
    base_amt = _dec(base_raw)
    if defl is not None and base_amt is not None:
        exp_lim = round_money(base_amt * defl)
        if abs(lim_r - exp_lim) > Decimal("0.05"):
            diags.append(
                VerificationDiagnostic(
                    code="nmck_deflator_mismatch",
                    level=4,
                    severity="warning",
                    message=f"НМЦК ({lim_r}) != база ({base_amt}) × индекс-дефлятор ({defl}) = {exp_lim}.",
                    non_reaskable=True,
                    expected=str(exp_lim),
                    actual=str(lim_r),
                    delta=str(lim_r - exp_lim),
                )
            )
    return diags


def _check_single_item_209_210(
    it: Mapping[str, Any],
    policy: VerificationPolicy,
    *,
    order_209_active: bool,
    order_210_active: bool,
) -> list[VerificationDiagnostic]:
    raw_attrs = it.get("attributes")
    attrs = raw_attrs if isinstance(raw_attrs, Mapping) else {}
    raw_attr_nr_sp = attrs.get("nr_sp")
    raw_it_nr_sp = it.get("nr_sp")
    nr_sp = (
        raw_attr_nr_sp
        if isinstance(raw_attr_nr_sp, Mapping)
        else (raw_it_nr_sp if isinstance(raw_it_nr_sp, Mapping) else {})
    )
    if not attrs and not nr_sp:
        return []
    out: list[VerificationDiagnostic] = []
    ridx = it.get("row_index", it.get("row"))
    row_i = ridx if isinstance(ridx, int) else None
    nr_item_raw = nr_sp.get("nr_table_item") if nr_sp.get("nr_table_item") is not None else attrs.get("nr_table_item")
    nr_item = (
        int(nr_item_raw)
        if isinstance(nr_item_raw, int) or (isinstance(nr_item_raw, str) and nr_item_raw.isdigit())
        else None
    )
    if order_209_active and nr_item in policy.order_209_banned_nr_items:
        candidates = [_dec(nr_sp.get("nr_coeff") if nr_sp.get("nr_coeff") is not None else attrs.get("nr_coeff"))]
        candidates.extend(
            _dec(mod["value"])
            for mod in attrs.get("modifiers", ())
            if isinstance(mod, Mapping) and mod.get("value") is not None
        )
        banned_hit = next((cv for cv in candidates if cv is not None and cv in policy.order_209_banned_coeffs), None)
        if banned_hit is not None:
            out.append(
                VerificationDiagnostic(
                    code="audit_209_pr_banned_coeff",
                    level=4,
                    severity="warning",
                    message=f"Аудит 209/пр (п. 27.1 812/пр): коэффициент K={banned_hit} запрещён для п. {nr_item} таблицы НР.",
                    non_reaskable=True,
                    row_index=row_i,
                    actual=str(banned_hit),
                )
            )
    sp_val = _dec(nr_sp.get("sp_rate_base") if nr_sp.get("sp_rate_base") is not None else attrs.get("sp_rate_base"))
    if (
        order_210_active
        and sp_val is not None
        and (sp_val < policy.order_210_sp_min or sp_val > policy.order_210_sp_max)
    ):
        out.append(
            VerificationDiagnostic(
                code="audit_210_pr_sp_range",
                level=4,
                severity="warning",
                message=(
                    f"Аудит 210/пр: ставка СП {sp_val}% выходит за допустимый диапазон "
                    f"{policy.order_210_sp_min}%–{policy.order_210_sp_max}%."
                ),
                non_reaskable=True,
                row_index=row_i,
                actual=str(sp_val),
            )
        )
    return out


def _check_item_order_209_210(
    items: Sequence[Mapping[str, Any]],
    policy: VerificationPolicy,
    *,
    order_209_active: bool,
    order_210_active: bool,
) -> list[VerificationDiagnostic]:
    diags: list[VerificationDiagnostic] = []
    for it in items:
        if it.get("row_type", "item") != "item":
            continue
        diags.extend(
            _check_single_item_209_210(it, policy, order_209_active=order_209_active, order_210_active=order_210_active)
        )
    return diags


def verify_regulatory_2026(
    estimate: Mapping[str, Any],
    items: Sequence[Mapping[str, Any]],
    passport: Mapping[str, Any],
    tax_regime: str | None,
    policy: VerificationPolicy,
) -> list[VerificationDiagnostic]:
    """Run 2026 regulatory compliance checks for Orders 209/пр, 210/пр, and 42/пр."""
    eff_date = _doc_date_str(estimate, passport)
    order_209_active = eff_date is None or eff_date >= policy.order_209_effective_date
    order_210_active = eff_date is not None and eff_date >= policy.order_209_effective_date
    order_42_active = eff_date is not None and eff_date >= policy.order_42_effective_date

    diags = _check_item_order_209_210(
        items, policy, order_209_active=order_209_active, order_210_active=order_210_active
    )
    if not order_42_active:
        return diags

    if tax_regime == "transitional_vat_20" and not passport.get("transitional_contract"):
        diags.append(
            VerificationDiagnostic(
                code="vat_rate_inertia_20_vs_22",
                level=4,
                severity="warning",
                message="Аудит 42/пр (2026): ставка НДС 20% без признака переходного контракта (ожидается 22%).",
                non_reaskable=True,
                expected="22",
                actual="20",
            )
        )
    calc_method = str(estimate.get("calc_method") or passport.get("calc_method") or "")
    reg_base = norm_text(str(estimate.get("regulatory_base") or passport.get("regulatory_base") or ""))
    if calc_method == "resource_index" and "фер-2001" in reg_base:
        diags.append(
            VerificationDiagnostic(
                code="audit_42_pr_outdated_base",
                level=4,
                severity="warning",
                message="Аудит 42/пр: РИМ в 2026 г. не должен ссылаться на устаревшую базу ФЕР-2001.",
                non_reaskable=True,
            )
        )
    has_indexed = any(it.get("index_value") is not None for it in items)
    if has_indexed and not passport.get("index_letter"):
        diags.append(
            VerificationDiagnostic(
                code="audit_42_pr_missing_index_letter",
                level=4,
                severity="info",
                message="Аудит 42/пр: указаны индексы, но в паспорте отсутствует ссылка на письмо Минстроя.",
                non_reaskable=True,
            )
        )
    return diags
