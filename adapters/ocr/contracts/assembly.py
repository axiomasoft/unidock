"""Assembled page/table/block contracts shared between OCR assembly and benchmarks."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class AssembledCell:
    """Single assembled table cell with provenance and 4-state numeric classification."""

    row: int
    col: int
    rowspan: int
    colspan: int
    text: str
    bbox_mpt: tuple[float, float, float, float]
    value_state: str
    is_critical_numeric: bool
    conflict: bool = False
    resolution: dict[str, Any] | None = None


@dataclass(frozen=True)
class AssembledTable:
    """Single assembled table block in page visual coordinates."""

    table_id: int
    bbox_mpt: tuple[float, float, float, float]
    n_rows: int
    n_cols: int
    cells: tuple[AssembledCell, ...] = ()
    source: str = "ruled"


@dataclass(frozen=True)
class AssembledBlock:
    """Generic assembled page block (paragraph, heading, table, seal, figure)."""

    kind: str
    bbox_mpt: tuple[float, float, float, float]
    text: str = ""
    order: int = 0
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AssembledPage:
    """Canonical assembled visual page snapshot."""

    page_num: int
    width_mpt: float
    height_mpt: float
    blocks: tuple[AssembledBlock, ...] = ()
    tables: tuple[AssembledTable, ...] = ()
    gaps: tuple[str, ...] = ()


__all__ = ["AssembledBlock", "AssembledCell", "AssembledPage", "AssembledTable"]
