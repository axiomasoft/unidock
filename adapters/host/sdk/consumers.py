"""Consumers for paginated D18 host.read streams."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from adapters.wire import encode

from .schemas import validate_address


class ResultConsumer:
    """Overridable consumer for paginated D18 host.read streams."""

    def on_part(self, receipt: Mapping[str, Any], part: Mapping[str, Any]) -> None:
        return None

    def on_item(
        self,
        receipt: Mapping[str, Any],
        part: Mapping[str, Any],
        item: Mapping[str, Any],
    ) -> None:
        return None

    def on_gap(self, receipt: Mapping[str, Any], part: Mapping[str, Any], reason: str) -> None:
        return None

    def on_complete(self, receipt: Mapping[str, Any], summary: Mapping[str, Any]) -> None:
        return None

    def save_cursor(self, receipt: Mapping[str, Any], cursor: dict[str, Any] | None) -> None:
        return None

    def load_cursor(self, receipt: Mapping[str, Any]) -> dict[str, Any] | None:
        return None


@dataclass
class CollectingResultConsumer(ResultConsumer):
    """Concrete consumer validating addresses, deduplicating items, and preserving gaps."""

    parts: list[dict[str, Any]] = field(default_factory=list)
    items: list[dict[str, Any]] = field(default_factory=list)
    gaps: list[dict[str, Any]] = field(default_factory=list)
    summary: dict[str, Any] | None = None
    _seen_addresses: set[bytes] = field(default_factory=set, repr=False)
    _seen_parts: set[str] = field(default_factory=set, repr=False)
    _cursors: dict[str, dict[str, Any] | None] = field(default_factory=dict, repr=False)

    def on_part(self, receipt: Mapping[str, Any], part: Mapping[str, Any]) -> None:
        pid = str(part["id"])
        if pid not in self._seen_parts:
            self._seen_parts.add(pid)
            self.parts.append(dict(part))

    def on_item(
        self,
        receipt: Mapping[str, Any],
        part: Mapping[str, Any],
        item: Mapping[str, Any],
    ) -> None:
        addr = validate_address(item["address"])
        key = encode(addr)
        if key in self._seen_addresses:
            return
        self._seen_addresses.add(key)
        self.items.append({"address": addr, "value": item["value"]})

    def on_gap(self, receipt: Mapping[str, Any], part: Mapping[str, Any], reason: str) -> None:
        self.gaps.append({"part": part["id"], "ordinal": part["ordinal"], "reason": reason})

    def on_complete(self, receipt: Mapping[str, Any], summary: Mapping[str, Any]) -> None:
        self.summary = dict(summary)

    def save_cursor(self, receipt: Mapping[str, Any], cursor: dict[str, Any] | None) -> None:
        self._cursors[str(receipt["rev"])] = dict(cursor) if cursor is not None else None

    def load_cursor(self, receipt: Mapping[str, Any]) -> dict[str, Any] | None:
        cur = self._cursors.get(str(receipt["rev"]))
        return dict(cur) if cur is not None else None
