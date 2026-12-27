"""Exact USD-8 billing reservation, freeze, release, and idempotent invoice reconciliation (D14)."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
import threading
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
    cache_read_per_1m_usd8: int | None = None

    def estimate_usd8(
        self,
        input_tokens: int,
        output_tokens: int,
        *,
        cached_input_tokens: int = 0,
    ) -> int | None:
        if self.input_per_1m_usd8 is None or self.output_per_1m_usd8 is None:
            return None
        _usd8(self.input_per_1m_usd8, "input_per_1m")
        _usd8(self.output_per_1m_usd8, "output_per_1m")
        _usd8(input_tokens, "input_tokens")
        _usd8(output_tokens, "output_tokens")
        _usd8(cached_input_tokens, "cached_input_tokens")
        if input_tokens < 0 or output_tokens < 0 or cached_input_tokens < 0:
            raise ValueError("negative_tokens")
        if cached_input_tokens > input_tokens:
            raise ValueError("cached_exceeds_input")
        if self.cache_read_per_1m_usd8 is not None:
            _usd8(self.cache_read_per_1m_usd8, "cache_read_per_1m")
            cache_rate = self.cache_read_per_1m_usd8
        else:
            cache_rate = self.input_per_1m_usd8
        fresh_input_tokens = input_tokens - cached_input_tokens
        num = (
            fresh_input_tokens * self.input_per_1m_usd8
            + cached_input_tokens * cache_rate
            + output_tokens * self.output_per_1m_usd8
        )
        return (num + 999_999) // 1_000_000


def estimate_preflight_reserve_usd8(
    price_card: PriceCard,
    *,
    visual_tokens: int,
    user_tokens: int,
    system_tokens: int,
    slot_count: int,
    cache_warm: bool = False,
) -> int | None:
    """Compute integer USD-8 preflight reserve cap with ceiling rounding."""
    _usd8(visual_tokens, "visual_tokens")
    _usd8(user_tokens, "user_tokens")
    _usd8(system_tokens, "system_tokens")
    _usd8(slot_count, "slot_count")
    if visual_tokens < 0 or user_tokens < 0 or system_tokens < 0 or slot_count <= 0:
        raise ValueError("invalid_token_estimate")
    output_cap = 15 + 65 * slot_count
    total_input = visual_tokens + user_tokens + system_tokens
    cached = system_tokens if cache_warm else 0
    return price_card.estimate_usd8(total_input, output_cap, cached_input_tokens=cached)


@dataclass
class WalletReservation:
    attempt_id: str
    pool: str  # "primary" | "arbitration"
    cap_usd8: int
    state: str = "held"  # held | frozen | settled | released | discrepancy
    paid_usd8: int | None = None
    reason: str | None = None


class USD8Wallet:
    """Thread-safe integer USD-8 document wallet: 80% primary, 20% arbitration, max_retries=0."""

    max_retries = 0

    def __init__(self, limit_usd8: int, *, primary_ratio_bps: int = 8000) -> None:
        _usd8(limit_usd8, "limit_usd8")
        _usd8(primary_ratio_bps, "primary_ratio_bps")
        if limit_usd8 < 0:
            raise ValueError("negative_limit")
        if not 0 <= primary_ratio_bps <= 10_000:
            raise ValueError("invalid_primary_ratio_bps")
        self._lock = threading.RLock()
        self.limit_usd8 = limit_usd8
        self.primary_limit_usd8 = (limit_usd8 * primary_ratio_bps) // 10_000
        self.arbitration_limit_usd8 = limit_usd8 - self.primary_limit_usd8
        self.reservations: dict[str, WalletReservation] = {}

    def _pool_limit(self, pool: str) -> int:
        if pool == "primary":
            return self.primary_limit_usd8
        if pool == "arbitration":
            return self.arbitration_limit_usd8
        raise ValueError(f"invalid_pool:{pool}")

    def committed_usd8(self, pool: str = "total") -> int:
        with self._lock:
            total = 0
            for r in self.reservations.values():
                if pool != "total" and r.pool != pool:
                    continue
                total += r.paid_usd8 if r.paid_usd8 is not None else r.cap_usd8
            return total

    def held_usd8(self, pool: str = "total") -> int:
        with self._lock:
            return sum(
                r.cap_usd8
                for r in self.reservations.values()
                if (pool == "total" or r.pool == pool) and r.state in ("held", "frozen")
            )

    def remaining_usd8(self, pool: str = "primary") -> int:
        with self._lock:
            if pool == "total":
                return self.limit_usd8 - self.committed_usd8("total")
            return self._pool_limit(pool) - self.committed_usd8(pool)

    def reserve(self, attempt_id: str, amount_usd8: int, *, pool: str = "primary") -> bool:
        _usd8(amount_usd8, "amount_usd8")
        with self._lock:
            if amount_usd8 < 0 or attempt_id in self.reservations:
                return False
            if amount_usd8 > self.remaining_usd8(pool):
                return False
            self.reservations[attempt_id] = WalletReservation(
                attempt_id=attempt_id,
                pool=pool,
                cap_usd8=amount_usd8,
            )
            return True

    def freeze(self, attempt_id: str, *, reason: str = "unknown_outcome") -> None:
        with self._lock:
            r = self.reservations[attempt_id]
            if r.state in ("settled", "released", "discrepancy"):
                return
            r.state = "frozen"
            r.reason = reason

    def release(self, attempt_id: str, *, reason: str = "pre_dispatch_cancel") -> int:
        """Cancel a held pre-execution reservation so funds are returned to the pool."""
        with self._lock:
            r = self.reservations[attempt_id]
            if r.state == "released":
                return 0
            if r.state != "held":
                raise BillingDiscrepancyError(f"cannot_release:{attempt_id}:{r.state}")
            r.paid_usd8 = 0
            r.state = "released"
            r.reason = reason
            return r.cap_usd8

    def settle(self, attempt_id: str, actual_usd8: int) -> int:
        _usd8(actual_usd8, "actual_usd8")
        with self._lock:
            r = self.reservations[attempt_id]
            if r.state == "discrepancy":
                raise BillingDiscrepancyError(f"discrepancy_locked:{attempt_id}")
            if r.state == "released":
                raise BillingDiscrepancyError(f"already_released:{attempt_id}")
            if r.state == "settled":
                if r.paid_usd8 == actual_usd8:
                    return 0
                r.state = "discrepancy"
                raise BillingDiscrepancyError(f"conflicting_settlement:{attempt_id}")
            if actual_usd8 < 0 or actual_usd8 > r.cap_usd8:
                r.state = "discrepancy"
                raise BillingDiscrepancyError(f"over_cap:{attempt_id}:{actual_usd8}>{r.cap_usd8}")
            r.paid_usd8 = actual_usd8
            r.state = "settled"
            return r.cap_usd8 - actual_usd8

    def summary(self) -> dict[str, Any]:
        with self._lock:
            return {
                "limit_usd8": self.limit_usd8,
                "primary_limit_usd8": self.primary_limit_usd8,
                "arbitration_limit_usd8": self.arbitration_limit_usd8,
                "committed_primary_usd8": self.committed_usd8("primary"),
                "committed_arbitration_usd8": self.committed_usd8("arbitration"),
                "held_usd8": self.held_usd8("total"),
                "remaining_primary_usd8": self.remaining_usd8("primary"),
                "remaining_arbitration_usd8": self.remaining_usd8("arbitration"),
                "max_retries": self.max_retries,
            }


@dataclass
class ReserveEntry:
    attempt_id: str
    cap_usd8: int
    probe: bool
    state: str = "reserved"  # reserved | frozen | settled | released | discrepancy
    paid_usd8: int | None = None
    invoice_id: str | None = None
    reason: str | None = None


class BillingReconciler:
    """Thread-safe USD-8 reserve tracker, uncertain-call freezer, and idempotent invoice reconciler."""

    def __init__(self, budget_usd8: int, *, probe_budget_usd8: int | None = None) -> None:
        _usd8(budget_usd8, "budget")
        if budget_usd8 < 0:
            raise ValueError("negative_budget")
        if probe_budget_usd8 is not None:
            _usd8(probe_budget_usd8, "probe_budget")
            if probe_budget_usd8 < 0:
                raise ValueError("negative_probe_budget")
        self._lock = threading.RLock()
        self.budget_usd8 = budget_usd8
        self.probe_budget_usd8 = probe_budget_usd8
        self.entries: dict[str, ReserveEntry] = {}

    def committed_usd8(self, *, include_probes: bool = False) -> int:
        with self._lock:
            total = 0
            for entry in self.entries.values():
                if entry.probe and not include_probes:
                    continue
                total += entry.paid_usd8 if entry.paid_usd8 is not None else entry.cap_usd8
            return total

    def frozen_usd8(self) -> int:
        with self._lock:
            return sum(e.cap_usd8 for e in self.entries.values() if e.state == "frozen")

    def remaining_usd8(self, *, include_probes: bool = False) -> int:
        with self._lock:
            return self.budget_usd8 - self.committed_usd8(include_probes=include_probes)

    def reserve(self, attempt_id: str, cap_usd8: int, *, probe: bool = False) -> ReserveEntry:
        _usd8(cap_usd8, "cap")
        with self._lock:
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
        with self._lock:
            entry = self.entries[attempt_id]
            if entry.state in ("settled", "released", "discrepancy"):
                return entry
            entry.state = "frozen"
            entry.reason = reason
            return entry

    def release(self, attempt_id: str, *, reason: str = "pre_dispatch_cancel") -> ReserveEntry:
        with self._lock:
            entry = self.entries[attempt_id]
            if entry.state == "released":
                return entry
            if entry.state != "reserved":
                raise BillingDiscrepancyError(f"cannot_release:{attempt_id}:{entry.state}")
            entry.paid_usd8 = 0
            entry.state = "released"
            entry.reason = reason
            return entry

    def settle(self, attempt_id: str, invoice_id: str, actual_usd8: int) -> ReserveEntry:
        _usd8(actual_usd8, "actual")
        with self._lock:
            entry = self.entries[attempt_id]
            if entry.state == "discrepancy":
                raise BillingDiscrepancyError(f"discrepancy_locked:{attempt_id}")
            if entry.state == "released":
                raise BillingDiscrepancyError(f"already_released:{attempt_id}")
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
        with self._lock:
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
