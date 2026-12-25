"""Exact USD-8 billing reservation, freeze, and idempotent invoice reconciliation (D14)."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

USD_8_SCALE = 100_000_000  # 1 USD = 10^8 micro-nano units


class BillingDiscrepancyError(ValueError):
    """Raised when an invoice exceeds reserve cap or conflicts with an already-settled record."""


def _usd8(value: Any, name: str) -> int:
    if type(value) is not int:
        raise TypeError(f"{name}_must_be_int_usd8")
    return value


def usd_to_usd8(amount: Decimal | str) -> int:
    if not isinstance(amount, (Decimal, str)):
        raise TypeError("usd_must_be_decimal_or_str")
    value = Decimal(amount)
    if not value.is_finite() or value < 0:
        raise ValueError("negative_usd")
    return int((value * USD_8_SCALE).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def usd8_to_usd(units: int) -> Decimal:
    return (Decimal(units) / Decimal(USD_8_SCALE)).quantize(Decimal("0.00000001"))


@dataclass(frozen=True)
class PriceCard:
    """Per-1M token pricing in USD-8. None means unknown price (never coerced to 0)."""

    input_per_1m_usd8: int | None
    output_per_1m_usd8: int | None

    def estimate_usd8(self, input_tokens: int, output_tokens: int) -> int | None:
        if self.input_per_1m_usd8 is None or self.output_per_1m_usd8 is None:
            return None
        _usd8(self.input_per_1m_usd8, "input_per_1m")
        _usd8(self.output_per_1m_usd8, "output_per_1m")
        _usd8(input_tokens, "input_tokens")
        _usd8(output_tokens, "output_tokens")
        if input_tokens < 0 or output_tokens < 0:
            raise ValueError("negative_tokens")
        num = input_tokens * self.input_per_1m_usd8 + output_tokens * self.output_per_1m_usd8
        return (num + 999_999) // 1_000_000


@dataclass
class ReserveEntry:
    attempt_id: str
    cap_usd8: int
    probe: bool
    state: str = "reserved"  # reserved | frozen | settled | discrepancy
    paid_usd8: int | None = None
    invoice_id: str | None = None
    reason: str | None = None


class BillingReconciler:
    """Tracks USD-8 reserves, freezes uncertain calls, and reconciles invoices once."""

    def __init__(self, budget_usd8: int, *, probe_budget_usd8: int | None = None) -> None:
        _usd8(budget_usd8, "budget")
        if budget_usd8 < 0:
            raise ValueError("negative_budget")
        if probe_budget_usd8 is not None:
            _usd8(probe_budget_usd8, "probe_budget")
            if probe_budget_usd8 < 0:
                raise ValueError("negative_probe_budget")
        self.budget_usd8 = budget_usd8
        self.probe_budget_usd8 = probe_budget_usd8
        self.entries: dict[str, ReserveEntry] = {}

    def committed_usd8(self, *, include_probes: bool = False) -> int:
        total = 0
        for entry in self.entries.values():
            if entry.probe and not include_probes:
                continue
            total += entry.paid_usd8 if entry.paid_usd8 is not None else entry.cap_usd8
        return total

    def frozen_usd8(self) -> int:
        return sum(e.cap_usd8 for e in self.entries.values() if e.state == "frozen")

    def remaining_usd8(self, *, include_probes: bool = False) -> int:
        return self.budget_usd8 - self.committed_usd8(include_probes=include_probes)

    def reserve(self, attempt_id: str, cap_usd8: int, *, probe: bool = False) -> ReserveEntry:
        _usd8(cap_usd8, "cap")
        if attempt_id in self.entries:
            raise ValueError(f"duplicate_attempt:{attempt_id}")
        if cap_usd8 <= 0:
            raise ValueError("cap_must_be_positive")
        if probe:
            if self.probe_budget_usd8 is not None:
                used_probes = sum(
                    (e.paid_usd8 if e.paid_usd8 is not None else e.cap_usd8)
                    for e in self.entries.values()
                    if e.probe
                )
                if used_probes + cap_usd8 > self.probe_budget_usd8:
                    raise ValueError("probe_budget_exceeded")
        elif cap_usd8 > self.remaining_usd8():
            raise ValueError("budget_exceeded")
        entry = ReserveEntry(attempt_id=attempt_id, cap_usd8=cap_usd8, probe=probe)
        self.entries[attempt_id] = entry
        return entry

    def freeze(self, attempt_id: str, *, reason: str = "unknown") -> ReserveEntry:
        entry = self.entries[attempt_id]
        if entry.state in ("settled", "discrepancy"):
            return entry
        entry.state = "frozen"
        entry.reason = reason
        return entry

    def settle(self, attempt_id: str, invoice_id: str, actual_usd8: int) -> ReserveEntry:
        _usd8(actual_usd8, "actual")
        entry = self.entries[attempt_id]
        if entry.state == "discrepancy":
            raise BillingDiscrepancyError(f"discrepancy_locked:{attempt_id}")
        if entry.state == "settled":
            if entry.invoice_id == invoice_id and entry.paid_usd8 == actual_usd8:
                return entry  # idempotent replay
            entry.state = "discrepancy"
            raise BillingDiscrepancyError(f"conflicting_invoice:{attempt_id}")
        if actual_usd8 < 0 or actual_usd8 > entry.cap_usd8:
            entry.state = "discrepancy"
            raise BillingDiscrepancyError(f"invoice_over_cap:{attempt_id}:{actual_usd8}>{entry.cap_usd8}")
        entry.paid_usd8 = actual_usd8
        entry.invoice_id = invoice_id
        entry.state = "settled"
        return entry

    def summary(self) -> dict[str, Any]:
        return {
            "budget_usd8": self.budget_usd8,
            "committed_prod_usd8": self.committed_usd8(include_probes=False),
            "committed_probe_usd8": sum(
                (e.paid_usd8 if e.paid_usd8 is not None else e.cap_usd8)
                for e in self.entries.values()
                if e.probe
            ),
            "frozen_usd8": self.frozen_usd8(),
            "remaining_usd8": self.remaining_usd8(),
            "discrepancies": sum(1 for e in self.entries.values() if e.state == "discrepancy"),
        }
