"""Exact Coverage Accounting `A ⊔ I ⊔ G = S` with interval compression for large documents."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any


def compress_ignored_intervals(
    ignored_in_order: Sequence[tuple[str, str]],
) -> list[dict[str, Any]]:
    """Compresses adjacent ignored addresses sharing the same reason into compact ranges.

    Reduces 25,000+ ignored entries on 500-page documents down to a bounded list of intervals.
    """
    if not ignored_in_order:
        return []
    out: list[dict[str, Any]] = []
    run_start, run_reason = ignored_in_order[0]
    run_end = run_start
    run_count = 1
    for addr, reason in ignored_in_order[1:]:
        if reason == run_reason:
            run_end = addr
            run_count += 1
        else:
            if run_count == 1:
                out.append({"address": run_start, "reason": run_reason})
            else:
                out.append(
                    {
                        "start_address": run_start,
                        "end_address": run_end,
                        "count": run_count,
                        "reason": run_reason,
                    }
                )
            run_start = run_end = addr
            run_reason = reason
            run_count = 1
    if run_count == 1:
        out.append({"address": run_start, "reason": run_reason})
    else:
        out.append(
            {
                "start_address": run_start,
                "end_address": run_end,
                "count": run_count,
                "reason": run_reason,
            }
        )
    return out


class CoverageAccountant:
    """Tracks every source address across disjoint buckets A (accepted), I (ignored), G (gap)."""

    def __init__(self, source_addresses: Sequence[str]) -> None:
        self._source_order: list[str] = list(source_addresses)
        self._source_set: set[str] = set(self._source_order)
        self._seen: dict[str, int] = {}
        self._accepted: list[str] = []
        self._ignored: list[tuple[str, str]] = []
        self._gaps: list[str] = []
        self._foreign: list[str] = []

    def _record(self, address: str) -> None:
        self._seen[address] = self._seen.get(address, 0) + 1
        if address not in self._source_set:
            self._foreign.append(address)

    def accept(self, address: str) -> None:
        self._record(address)
        self._accepted.append(address)

    def ignore(self, address: str, reason: str = "non_content") -> None:
        self._record(address)
        self._ignored.append((address, reason))

    def has_seen(self, address: str) -> bool:
        return address in self._seen

    def gap(self, address: str) -> None:
        self._record(address)
        self._gaps.append(address)

    def finalize(self, *, compress: bool = True) -> dict[str, Any]:
        missing = [a for a in self._source_order if a not in self._seen]
        duplicates = sorted(a for a, count in self._seen.items() if count > 1)
        foreign = list(self._foreign)
        total_partition = len(self._accepted) + len(self._ignored) + len(self._gaps)
        balanced = not missing and not duplicates and not foreign and total_partition == len(self._source_order)
        if compress:
            ignored_entries = compress_ignored_intervals(self._ignored)
        else:
            ignored_entries = [{"address": a, "reason": r} for a, r in self._ignored]
        return {
            "source_addresses_count": len(self._source_order),
            "accepted_count": len(self._accepted),
            "ignored_count": len(self._ignored),
            "gap_count": len(self._gaps),
            "missing_addresses": missing,
            "duplicate_addresses": duplicates,
            "foreign_addresses": foreign,
            "accepted_addresses": list(self._accepted),
            "explicitly_ignored": ignored_entries,
            "gap_addresses": list(self._gaps),
            "balanced": balanced,
        }
