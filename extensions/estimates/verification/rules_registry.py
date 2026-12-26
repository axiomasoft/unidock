"""Typed VerificationPolicy and extensible VerificationRuleRegistry (exact Decimal, zero regex)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from extensions.estimates.verification.models import VerificationDiagnostic


@dataclass(frozen=True)
class VerificationPolicy:
    """Frozen policy driving all 4 verification levels and 2026 regulatory audits."""

    line_rounding_tolerance_rub: Decimal = Decimal("0.00")
    line_rounding_tolerance_pct: Decimal = Decimal("0")
    section_tolerance_pct: Decimal = Decimal("0")
    scale_thousand_tolerance_rub: Decimal = Decimal("5.00")
    sum_policy: str = "A"
    rounding_mode: str = "half_up"
    whole_ruble_min_rows: int = 5
    whole_ruble_ratio: Decimal = Decimal("0.9")
    usn_compensation_nr_share: Decimal = Decimal("0.1712")
    usn_compensation_sp_share: Decimal = Decimal("0.15")
    usn_input_vat_rate: Decimal = Decimal("0.22")
    allowed_vat_rates: tuple[str, ...] = ("22", "20", "10", "7", "5", "0")
    inclusive_vat_tokens: tuple[str, ...] = ("в т.ч. ндс", "в том числе ндс", "включая ндс")
    order_209_effective_date: str = "2026-10-20"
    order_209_banned_nr_items: frozenset[int] = frozenset({109, 110, 112, 113})
    order_209_banned_coeffs: frozenset[Decimal] = frozenset({Decimal("1.03"), Decimal("1.15")})
    order_210_sp_min: Decimal = Decimal("36")
    order_210_sp_max: Decimal = Decimal("140")
    order_42_effective_date: str = "2026-01-01"
    min_cost_coverage_ratio: Decimal = Decimal("0.95")
    nmck_variance_ratio: Decimal = Decimal("0.10")

    @classmethod
    def from_mapping(cls, cfg: Mapping[str, Any] | None) -> "VerificationPolicy":
        if not cfg:
            return cls()
        return cls(
            line_rounding_tolerance_rub=Decimal(str(cfg.get("line_rounding_tolerance_rub", "0.00"))),
            line_rounding_tolerance_pct=Decimal(str(cfg.get("line_rounding_tolerance_pct", "0"))),
            section_tolerance_pct=Decimal(str(cfg.get("section_tolerance_pct", "0"))),
            scale_thousand_tolerance_rub=Decimal(str(cfg.get("scale_thousand_tolerance_rub", "5.00"))),
            sum_policy=str(cfg.get("sum_policy", "A")),
            rounding_mode=str(cfg.get("rounding_mode", "half_up")),
            whole_ruble_min_rows=int(cfg.get("whole_ruble_min_rows", 5)),
            whole_ruble_ratio=Decimal(str(cfg.get("whole_ruble_ratio", "0.9"))),
            usn_compensation_nr_share=Decimal(str(cfg.get("usn_compensation_nr_share", "0.1712"))),
            usn_compensation_sp_share=Decimal(str(cfg.get("usn_compensation_sp_share", "0.15"))),
            usn_input_vat_rate=Decimal(str(cfg.get("usn_input_vat_rate", "0.22"))),
            allowed_vat_rates=tuple(str(r) for r in cfg.get("allowed_vat_rates", ("22", "20", "10", "7", "5", "0"))),
            inclusive_vat_tokens=tuple(
                str(t) for t in cfg.get("inclusive_vat_tokens", ("в т.ч. ндс", "в том числе ндс", "включая ндс"))
            ),
            order_209_effective_date=str(cfg.get("order_209_effective_date", "2026-10-20")),
            order_209_banned_nr_items=frozenset(int(x) for x in cfg.get("order_209_banned_nr_items", (109, 110, 112, 113))),
            order_209_banned_coeffs=frozenset(
                Decimal(str(x)) for x in cfg.get("order_209_banned_coeffs", ("1.03", "1.15"))
            ),
            order_210_sp_min=Decimal(str(cfg.get("order_210_sp_min", "36"))),
            order_210_sp_max=Decimal(str(cfg.get("order_210_sp_max", "140"))),
            order_42_effective_date=str(cfg.get("order_42_effective_date", "2026-01-01")),
            min_cost_coverage_ratio=Decimal(str(cfg.get("min_cost_coverage_ratio", "0.95"))),
            nmck_variance_ratio=Decimal(str(cfg.get("nmck_variance_ratio", "0.10"))),
        )


@dataclass(frozen=True)
class VerificationContext:
    estimate: Mapping[str, Any]
    policy: VerificationPolicy
    item_sum: Decimal
    has_priced_item: bool
    auth_total: str | None
    tax_regime: str | None
    resolved_vat_rate: str | None
    nmck_limit: Decimal | str | None = None


RuleFn = Callable[[VerificationContext], list[VerificationDiagnostic]]


@dataclass(frozen=True)
class VerificationRule:
    rule_id: str
    level: int
    fn: RuleFn


class VerificationRuleRegistry:
    """Ordered registry of typed Decimal verification rules across Levels 1-4."""

    def __init__(self, rules: tuple[VerificationRule, ...] = ()) -> None:
        self._rules: list[VerificationRule] = list(rules)

    def register(self, rule: VerificationRule) -> "VerificationRuleRegistry":
        self._rules.append(rule)
        return self

    def list_rule_ids(self) -> tuple[str, ...]:
        return tuple(r.rule_id for r in self._rules)

    def run(self, ctx: VerificationContext) -> list[VerificationDiagnostic]:
        out: list[VerificationDiagnostic] = []
        for rule in self._rules:
            out.extend(rule.fn(ctx))
        return out
