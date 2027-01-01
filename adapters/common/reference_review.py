"""Approval rules shared by the review service and the offline reference tools."""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import Any


class ReviewScope(StrEnum):
    INDIVIDUAL = "individual"
    BATCH = "batch"
    UNSPECIFIED = "unspecified"


def individual_gold(snapshot: Mapping[str, Any]) -> bool:
    prov = snapshot.get("provenance")
    if not isinstance(prov, Mapping) or snapshot.get("status") != "gold_verified":
        return False
    reviewer = prov.get("reviewer")
    return (
        prov.get("review_scope") == ReviewScope.INDIVIDUAL
        and prov.get("human_verified") is True
        and isinstance(reviewer, str)
        and bool(reviewer.strip())
    )


def effective_status(snapshot: Mapping[str, Any]) -> str:
    """Legacy evidence remains on disk but cannot grant individual approval."""
    status = str(snapshot.get("status") or "silver")
    if status == "gold_verified" and not individual_gold(snapshot):
        return "silver"
    return status


def clear_review(prov: dict[str, Any]) -> None:
    """The next decision or document revision cannot inherit the prior signature."""
    for key in ("review_scope", "reviewed_at", "review_notes", "verification_visa", "part_visas"):
        prov.pop(key, None)
    prov.update(reviewer=None, human_verified=False)
