"""Optional IFC 4.3 (ISO 16739-1:2024) / Qto_* offline contract outside core.

Implements composite-wall deduplication (`IfcWall` + `IfcCovering`) over normalized
quantity records. External engines (`IfcOpenShell >= 0.8.5` / `ifc-lite-core`) are
strictly optional and isolated from core containers.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
import importlib.util
from typing import Any

from extensions.estimates.parsers.xml_common import make_address, parse_four_state_decimal


@dataclass(frozen=True)
class IfcEngineStatus:
    available: bool
    engine: str | None
    reason: str | None


def detect_ifc_engine() -> IfcEngineStatus:
    """Check whether optional `ifcopenshell` is installed without importing core."""
    if importlib.util.find_spec("ifcopenshell") is not None:
        return IfcEngineStatus(available=True, engine="ifcopenshell", reason=None)
    return IfcEngineStatus(
        available=False,
        engine=None,
        reason="ifcopenshell_not_installed_offline_contract_only",
    )


def deduplicate_composite_walls(
    entities: Sequence[dict[str, Any]],
    *,
    part: str = "ifc",
    snap: str = "offline",
) -> dict[str, Any]:
    """Deduplicate `Qto_*` area/volume quantities for composite `IfcWall` + `IfcCovering`.

    When an `IfcCovering` declares `parent_wall_id` referencing an `IfcWall`, the wall's
    net area is kept while duplicate covering gross area is flagged `deduplicated` rather
    than double-counted.
    """
    walls_by_id: dict[str, dict[str, Any]] = {
        str(e["global_id"]): e for e in entities if e.get("ifc_class") == "IfcWall"
    }
    accepted: list[dict[str, Any]] = []
    deduplicated: list[dict[str, Any]] = []
    total_area = Decimal("0")

    for idx, ent in enumerate(entities, start=1):
        cls = ent.get("ifc_class")
        parent_id = ent.get("parent_wall_id")
        qty = parse_four_state_decimal(str(ent["qto_net_area"]) if ent.get("qto_net_area") is not None else None)
        addr = make_address(
            part=part,
            ref=str(ent.get("global_id") or f"ent{idx}"),
            path=f"/IfcProject[1]/{cls}[{idx}]",
            snap=snap,
        )
        record = {
            "global_id": ent.get("global_id"),
            "ifc_class": cls,
            "qto_net_area": qty.to_dict(),
            "address": addr,
        }
        if cls == "IfcCovering" and parent_id is not None and str(parent_id) in walls_by_id:
            record["deduplicated_against"] = str(parent_id)
            record["reason"] = "composite_wall_covering_overlap"
            deduplicated.append(record)
            continue
        if qty.value is not None:
            total_area += qty.value
        accepted.append(record)

    return {
        "schema": "ISO 16739-1:2024 (IFC 4.3)",
        "engine_status": detect_ifc_engine().__dict__,
        "accepted": accepted,
        "deduplicated": deduplicated,
        "total_net_area": format(total_area, "f"),
    }
