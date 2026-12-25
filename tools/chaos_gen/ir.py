"""Domain-neutral intermediate representation (DocIR) for Single-Source Dual Emitter."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
import hashlib
from typing import Any

from tools.eval.snapshots import validate_snapshot

VALUE_STATES = ("present", "zero", "empty", "absent", "gap")


def derive_doc_key(master_seed: int | str, family_idx: int, doc_idx: int) -> str:
    """Derive deterministic SHA-256(master_seed || family_idx || doc_idx) document key."""
    if family_idx < 0 or doc_idx < 0:
        raise ValueError("family_idx and doc_idx must be non-negative")
    payload = f"{master_seed}||{family_idx}||{doc_idx}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


@dataclass(frozen=True)
class ContentProfile:
    """External injectable content preset keeping the generator strictly domain-neutral."""

    doc_title: str = "Document Summary"
    section_prefix: str = "Section"
    item_prefix: str = "ITEM"
    units: tuple[str, ...] = ("u", "kg_n", "m_n", "box")
    sidebar_label: str = "REF-TAG"
    stamp_label: str = "SEAL-MARK"
    footnote_scale_tpl: str = "Scale factor x{factor}"
    headers: tuple[str, ...] = ("code", "qty", "unit", "rate", "total")


@dataclass(frozen=True)
class GlobalModifier:
    kind: str
    factor: Decimal
    scope: str
    footnote_ref: str | None = None
    text: str = ""
    block_id: str | None = None

    def to_snapshot_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "factor": format(self.factor, "f"),
            "scope": self.scope,
            "footnote_ref": self.footnote_ref,
            "text": self.text,
            "block_id": self.block_id,
        }


@dataclass(frozen=True)
class CellIR:
    row: int
    col: int
    text: str
    rowspan: int = 1
    colspan: int = 1
    critical: bool = False
    value_decimal: Decimal | None = None
    value_state: str = "present"
    scale_factor: Decimal = Decimal("1")
    author_error_in_source: bool = False
    author_expected_value: Decimal | None = None
    address_ref: str | None = None
    bbox_mpt: tuple[float, float, float, float] | None = None
    polygon_mpt: tuple[tuple[float, float], ...] | None = None

    def to_snapshot_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "row": self.row,
            "col": self.col,
            "rowspan": self.rowspan,
            "colspan": self.colspan,
            "text": self.text,
            "critical": self.critical,
            "value_state": self.value_state,
            "scale_factor": format(self.scale_factor, "f"),
            "author_error_in_source": self.author_error_in_source,
            "author_expected_value": (
                format(self.author_expected_value, "f")
                if self.author_expected_value is not None
                else None
            ),
            "address_ref": self.address_ref,
        }
        if self.bbox_mpt is not None:
            out["bbox"] = [round(v, 3) for v in self.bbox_mpt]
        if self.polygon_mpt is not None:
            out["polygon_mpt"] = [[round(x, 3), round(y, 3)] for x, y in self.polygon_mpt]
        return out


@dataclass(frozen=True)
class TableIR:
    rows: int
    cols: int
    cells: tuple[CellIR, ...]
    header_rows: tuple[int, ...] = (0,)

    def to_snapshot_dict(self) -> dict[str, Any]:
        return {
            "rows": self.rows,
            "cols": self.cols,
            "header_rows": list(self.header_rows),
            "cells": [c.to_snapshot_dict() for c in self.cells],
        }


@dataclass(frozen=True)
class BlockIR:
    block_id: str
    role: str
    bbox_mpt: tuple[float, float, float, float]
    text: str
    visibility: str = "visible"
    criticality: str = "normal"
    polygon_mpt: tuple[tuple[float, float], ...] | None = None
    value_state: str = "present"
    scale_factor: Decimal = Decimal("1")
    author_error_in_source: bool = False
    author_expected_value: Decimal | None = None
    address_ref: str | None = None
    table: TableIR | None = None
    numeric_checks: tuple[dict[str, Any], ...] = ()

    def to_snapshot_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "block_id": self.block_id,
            "role": self.role,
            "bbox": [round(v, 3) for v in self.bbox_mpt],
            "pdf_mpt": [round(v, 3) for v in self.bbox_mpt],
            "text": self.text,
            "visibility": self.visibility,
            "criticality": self.criticality,
            "value_state": self.value_state,
            "scale_factor": format(self.scale_factor, "f"),
            "author_error_in_source": self.author_error_in_source,
            "author_expected_value": (
                format(self.author_expected_value, "f")
                if self.author_expected_value is not None
                else None
            ),
            "address_ref": self.address_ref,
        }
        if self.polygon_mpt is not None:
            out["polygon_mpt"] = [[round(x, 3), round(y, 3)] for x, y in self.polygon_mpt]
        if self.table is not None:
            out["table"] = self.table.to_snapshot_dict()
        if self.numeric_checks:
            out["numeric_checks"] = [dict(c) for c in self.numeric_checks]
        return out


@dataclass(frozen=True)
class PageIR:
    page: int
    width_mpt: float
    height_mpt: float
    blocks: tuple[BlockIR, ...]
    rotation: int = 0
    inclusion_prob: float = 1.0
    strict_order_edges: tuple[tuple[str, str], ...] = ()
    global_modifiers: tuple[GlobalModifier, ...] = ()

    def to_snapshot_dict(self) -> dict[str, Any]:
        return {
            "page": self.page,
            "width_mpt": self.width_mpt,
            "height_mpt": self.height_mpt,
            "rotation": self.rotation,
            "inclusion_prob": self.inclusion_prob,
            "strict_order_edges": [list(e) for e in self.strict_order_edges],
            "global_modifiers": [m.to_snapshot_dict() for m in self.global_modifiers],
            "blocks": [b.to_snapshot_dict() for b in self.blocks],
        }


@dataclass(frozen=True)
class DocIR:
    snapshot_id: str
    doc_key: str
    family_id: str
    pages: tuple[PageIR, ...]
    global_modifiers: tuple[GlobalModifier, ...] = ()
    axis_summary: dict[str, Any] = field(default_factory=dict)


def emit_reference_snapshot(
    doc: DocIR,
    *,
    source_sha: str,
    cohort: str = "holdout",
    status: str = "gold_verified",
    generator_name: str = "chaos-gen/1",
) -> dict[str, Any]:
    """Emit and schema-validate a reference-snapshot/1 directly from DocIR."""
    snap = {
        "schema": "reference-snapshot/1",
        "snapshot_id": doc.snapshot_id,
        "source_sha": source_sha,
        "doc_key": doc.doc_key,
        "family_id": doc.family_id,
        "cohort": cohort,
        "status": status,
        "provenance": {
            "generator": generator_name,
            "model": None,
            "reviewer": "single-source-dual-emitter",
            "discrepancies": [],
            "axes": dict(doc.axis_summary),
        },
        "global_modifiers": [m.to_snapshot_dict() for m in doc.global_modifiers],
        "pages": [p.to_snapshot_dict() for p in doc.pages],
    }
    return validate_snapshot(snap)
