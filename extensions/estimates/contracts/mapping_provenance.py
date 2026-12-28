"""Lossless provenance copy helpers for Attached v2 <-> unidock estimate conversion."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from typing import Any

ESTIMATE_PROVENANCE_KEYS = (
    "estimate_id",
    "title",
    "start_page",
    "pages",
    "rows_expected",
    "rows_extracted",
    "detached_headers_linked",
    "confidence",
    "source_address",
    "sections",
    "columns",
    "work_types",
    "gaps",
    "validation_status",
    "validation_notes",
    "stitch_report",
    "position_manifest",
    "attributes",
)

ROW_PROVENANCE_KEYS = (
    "section_id",
    "section_title",
    "heading_path",
    "unit_base",
    "unit_multiplier",
    "extra_columns",
    "cell_states",
    "page",
    "row",
    "source_sheet_name",
    "address",
    "source_addresses",
)

RESOURCE_PROVENANCE_KEYS = (
    "unit_base",
    "unit_multiplier",
    "total_base",
    "total_curr",
    "source_location",
    "source_sheet_name",
    "address",
    "attributes",
)

TOTAL_PROVENANCE_KEYS = (
    "source_node_id",
    "source_parent_node_id",
    "section_id",
    "position",
    "page",
    "source_sheet_name",
    "address",
    "attributes",
)

_KNOWN_ROW_ATTRS = frozenset(
    {
        "vor_formula",
        "vor_project_link",
        "ks3_amounts",
        "modifiers",
        "equipment_transport_cost",
        "equipment_zsr_cost",
        "nr_sp",
    }
)


def attach_provenance(src: Mapping[str, Any], dst: dict[str, Any], keys: tuple[str, ...]) -> None:
    """Copy present provenance keys losslessly via deep copy."""
    for key in keys:
        if key in src:
            dst[key] = deepcopy(src[key])


def merge_extra_attrs(src_attrs: Mapping[str, Any], dst: dict[str, Any]) -> None:
    """Preserve any non-standard row attributes under `attributes` during lossless export."""
    extras = {k: deepcopy(v) for k, v in src_attrs.items() if k not in _KNOWN_ROW_ATTRS}
    if extras:
        dst["attributes"] = extras


def restore_row_provenance(
    src: Mapping[str, Any], dst: dict[str, Any], *, fallback_address: Mapping[str, Any] | None
) -> None:
    for key in ROW_PROVENANCE_KEYS:
        if key in src:
            dst[key] = deepcopy(src[key])
    if dst.get("address") is None and fallback_address is not None:
        dst["address"] = dict(fallback_address)
    extra_attrs = src.get("attributes")
    if isinstance(extra_attrs, Mapping):
        merged = dict(dst.get("attributes") or {})
        for k, v in extra_attrs.items():
            if k not in merged:
                merged[k] = deepcopy(v)
        if merged:
            dst["attributes"] = merged


def restore_estimate_provenance(
    src: Mapping[str, Any],
    dst: dict[str, Any],
    *,
    fallback_address: Mapping[str, Any] | None,
) -> None:
    for key in ESTIMATE_PROVENANCE_KEYS:
        if key in src:
            dst[key] = deepcopy(src[key])
    if dst.get("source_address") is None and fallback_address is not None:
        dst["source_address"] = dict(fallback_address)
