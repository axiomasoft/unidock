"""W3C PROV-DM DAG provenance builder and exact Decimal(prec=256, ROUND_HALF_UP) discrepancy helpers.

Domain-neutral and regex-free: safe to share across all D12/v2 extensions.
"""

from __future__ import annotations

import hashlib
import json
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Context, Decimal, localcontext
from typing import Any

DECIMAL_PREC = 256
DECIMAL_ROUNDING = ROUND_HALF_UP

PROV_ROLES = frozenset(
    {
        "primary_value",
        "header_context",
        "modifier",
        "tax_rule",
        "unit_scale",
        "arithmetic_evidence",
        "reconciliation_input",
    }
)

VALID_DISCREPANCY_CLASSES = frozenset(
    {
        "none",
        "source_author_error",
        "extraction_uncertainty",
    }
)

VALID_CELL_STATES = frozenset({"present", "zero", "empty", "absent", "gap"})


def decimal_context_256() -> Context:
    """Returns exact Decimal context mandated by DomainModule v2."""
    return Context(prec=DECIMAL_PREC, rounding=DECIMAL_ROUNDING)


@dataclass(frozen=True)
class DecimalPair:
    observed_decimal: Decimal | None
    recomputed_decimal: Decimal | None
    discrepancy_class: str
    cell_state: str
    address: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "observed_decimal": str(self.observed_decimal) if self.observed_decimal is not None else None,
            "recomputed_decimal": str(self.recomputed_decimal) if self.recomputed_decimal is not None else None,
            "discrepancy_class": self.discrepancy_class,
            "cell_state": self.cell_state,
            "address": dict(self.address),
        }


def classify_discrepancy(
    observed: Decimal | str | None,
    recomputed: Decimal | str | None,
    *,
    tolerance: Decimal = Decimal("0.01"),
    extraction_confidence: Decimal | str = Decimal("1.0"),
    confidence_threshold: Decimal = Decimal("0.85"),
    cell_state: str = "present",
    address: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compares observed vs recomputed decimals under prec=256 ROUND_HALF_UP."""
    if cell_state not in VALID_CELL_STATES:
        raise ValueError(f"invalid_cell_state:{cell_state}")
    with localcontext(decimal_context_256()):
        obs = Decimal(str(observed)) if observed is not None else None
        rec = Decimal(str(recomputed)) if recomputed is not None else None
        conf = Decimal(str(extraction_confidence))
        tol = Decimal(str(tolerance))
        if obs is None and rec is None:
            disc = "none"
        elif obs is None or rec is None:
            disc = "extraction_uncertainty"
        elif abs(obs - rec) <= tol:
            disc = "none"
        elif conf < confidence_threshold:
            disc = "extraction_uncertainty"
        else:
            disc = "source_author_error"
    return DecimalPair(
        observed_decimal=obs,
        recomputed_decimal=rec,
        discrepancy_class=disc,
        cell_state=cell_state,
        address=dict(address or {}),
    ).to_dict()


@dataclass(frozen=True)
class ProvEdge:
    source_id: str
    target_id: str
    role: str
    address: dict[str, Any]
    source_rev: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "target_id": self.target_id,
            "role": self.role,
            "address": dict(self.address),
            "source_rev": self.source_rev,
        }


def compute_dag_merkle_sha256(edges: Sequence[ProvEdge | Mapping[str, Any]]) -> str:
    """Canonical SHA-256 Merkle root matching Rust `compute_dag_merkle_sha256` byte-for-byte.

    Promotes unpaired odd nodes without duplication and binds the leaf count in the
    `prov-root/1` tag to prevent odd-leaf second-preimage collisions (`[A,B,C] != [A,B,C,C]`).
    """
    leaves: list[str] = []
    for raw in edges:
        if isinstance(raw, ProvEdge):
            src, tgt, role, rev, addr = raw.source_id, raw.target_id, raw.role, raw.source_rev or "", raw.address
        else:
            src = str(raw["source_id"])
            tgt = str(raw["target_id"])
            role = str(raw["role"])
            rev = str(raw.get("source_rev") or "")
            addr = raw.get("address") or {}
        h = hashlib.sha256()
        h.update(b"prov-edge/1")
        h.update(src.encode("utf-8"))
        h.update(b"\0")
        h.update(tgt.encode("utf-8"))
        h.update(b"\0")
        h.update(role.encode("utf-8"))
        h.update(b"\0")
        h.update(rev.encode("utf-8"))
        h.update(b"\0")
        h.update(json.dumps(addr, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
        leaves.append(h.hexdigest())
    leaves.sort()
    if not leaves:
        return hashlib.sha256(b"prov-dag-empty/1").hexdigest()
    leaf_count = len(leaves)
    layer = leaves
    while len(layer) > 1:
        nxt: list[str] = []
        for idx in range(0, len(layer), 2):
            if idx + 1 < len(layer):
                h = hashlib.sha256()
                h.update(b"prov-node/1")
                h.update(layer[idx].encode("utf-8"))
                h.update(b":")
                h.update(layer[idx + 1].encode("utf-8"))
                nxt.append(h.hexdigest())
            else:
                # Promote unpaired odd node without duplication.
                nxt.append(layer[idx])
        layer = nxt
    root = hashlib.sha256()
    root.update(b"prov-root/1")
    root.update(leaf_count.to_bytes(8, "big", signed=False))
    root.update(layer[0].encode("utf-8"))
    return root.hexdigest()


def ensure_acyclic(edges: Sequence[ProvEdge]) -> None:
    """Kahn topological cycle check; raises ValueError on any cycle or invalid role."""
    adj: dict[str, list[str]] = {}
    indeg: dict[str, int] = {}
    for e in edges:
        if e.role not in PROV_ROLES:
            raise ValueError(f"invalid_prov_role:{e.role}")
        if not e.source_id or not e.target_id or e.source_id == e.target_id:
            raise ValueError(f"invalid_prov_edge:{e.source_id}->{e.target_id}")
        indeg.setdefault(e.source_id, 0)
        indeg[e.target_id] = indeg.get(e.target_id, 0) + 1
        adj.setdefault(e.source_id, []).append(e.target_id)
    queue = deque(node for node, deg in indeg.items() if deg == 0)
    visited = 0
    while queue:
        node = queue.popleft()
        visited += 1
        for nxt in adj.get(node, ()):
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                queue.append(nxt)
    if visited != len(indeg):
        raise ValueError("prov_dag_cycle_detected")


class ProvDagBuilder:
    """Incremental W3C PROV-DM DAG builder with Merkle root and invalidation records."""

    def __init__(self, *, gate_epoch: int = 1, agent: str = "domain_module") -> None:
        self.gate_epoch = int(gate_epoch)
        self.agent = str(agent)
        self._entities: list[dict[str, Any]] = []
        self._activities: list[dict[str, Any]] = [
            {"id": f"act:{agent}:{gate_epoch}", "agent": agent, "gate_epoch": int(gate_epoch)}
        ]
        self._edges: list[ProvEdge] = []
        self._invalidations: list[dict[str, Any]] = []

    def add_entity(
        self,
        entity_id: str,
        *,
        kind: str = "entity",
        source_rev: str | None = None,
        address: Mapping[str, Any] | None = None,
    ) -> None:
        self._entities.append(
            {
                "id": entity_id,
                "kind": kind,
                "source_rev": source_rev,
                "address": dict(address) if address is not None else None,
            }
        )

    def add_derivation(
        self,
        source_id: str,
        target_id: str,
        role: str,
        address: Mapping[str, Any] | None = None,
        *,
        source_rev: str | None = None,
    ) -> None:
        if role not in PROV_ROLES:
            raise ValueError(f"invalid_prov_role:{role}")
        self._edges.append(
            ProvEdge(
                source_id=source_id,
                target_id=target_id,
                role=role,
                address=dict(address or {}),
                source_rev=source_rev,
            )
        )

    def add_invalidation(
        self,
        entity_id: str,
        reason: str,
        *,
        epoch: int | None = None,
        source_rev: str | None = None,
    ) -> None:
        self._invalidations.append(
            {
                "entity_id": entity_id,
                "reason": reason,
                "epoch": int(self.gate_epoch if epoch is None else epoch),
                "source_rev": source_rev,
            }
        )

    def build(self) -> dict[str, Any]:
        ensure_acyclic(self._edges)
        merkle = compute_dag_merkle_sha256(self._edges)
        out: dict[str, Any] = {
            "entities": list(self._entities),
            "activities": list(self._activities),
            "wasDerivedFrom": [e.to_dict() for e in self._edges],
            "dag_merkle_sha256": merkle,
        }
        if self._invalidations:
            out["wasInvalidatedBy"] = list(self._invalidations)
        return out
