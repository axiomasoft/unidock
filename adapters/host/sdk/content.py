"""Snapshot-wide content counts. A gap may still contain a stored block prefix."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .errors import ReceiptConflictError, SchemaError


def summarize(inventory: str, readable: int, gaps: int, partial_gaps: int) -> dict[str, Any]:
    state = "partial"
    if inventory == "complete":
        if gaps == 0:
            state = "complete"
        elif not (readable or partial_gaps):
            state = "unreadable"
    return {"state": state, "readable_parts": readable, "gap_parts": gaps, "partial_gap_parts": partial_gaps}


def check_summary(data: Mapping[str, Any], summary: Mapping[str, Any]) -> None:
    """Cross-check a negotiated summary against its already validated base reply."""
    readable, gaps, prefix = (summary[k] for k in ("readable_parts", "gap_parts", "partial_gap_parts"))
    total = readable + gaps
    complete = data["inventory"] == "complete"
    part = data.get("part")
    if (
        any(type(count) is not int for count in (readable, gaps, prefix))
        or total < 1
        or prefix > gaps
        or data["expected"] != (total if complete else None)
        or summary != summarize(data["inventory"], readable, gaps, prefix)
    ):
        raise SchemaError("inconsistent_content_summary", code="BadSchema")
    if part is None:
        if not (readable or prefix):
            raise SchemaError("item_without_readable_content", code="BadSchema")
        return
    available = readable
    if part["state"] == "gap":
        available = prefix if part["blocks"] else gaps - prefix
    if not available or part["ordinal"] >= total:
        raise SchemaError("part_content_mismatch", code="BadSchema")


class PartCounts:
    """Count distinct parts across pages without inferring lost history on resume."""

    def __init__(self, *, resumed: bool) -> None:
        self.resumed = resumed
        self.parts: dict[str, tuple[str, int]] = {}
        self.gaps = 0
        self.partial_gaps = 0

    def observe(self, part: Mapping[str, Any]) -> bool:
        """Return True once for each gap, even if its blocks span multiple pages."""
        key = part["id"]
        state = part["state"], part["blocks"]
        if key in self.parts:
            if self.parts[key] != state:
                raise ReceiptConflictError("part_changed_mid_read", code="Conflict")
            return False
        self.parts[key] = state
        if part["state"] != "gap":
            return False
        self.gaps += 1
        if part["blocks"]:
            self.partial_gaps += 1
        return True

    def finish(self, page: Mapping[str, Any]) -> dict[str, Any]:
        if self.resumed:
            return {}
        calculated = summarize(page["inventory"], len(self.parts) - self.gaps, self.gaps, self.partial_gaps)
        if page.get("content_summary", calculated) != calculated:
            raise ReceiptConflictError("content_summary_mismatch", code="Conflict")
        check_summary(page, calculated)
        return {"content_summary": calculated}
