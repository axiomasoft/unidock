"""Level 3 VoI probe ranking (exact Decimal) and non-mutating lib_ir_overlay builder."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from decimal import Decimal, localcontext

from adapters.ocr.verifier.models import (
    Diagnosis,
    MathGraph,
    OverlayRecord,
    ProbeCandidate,
    format_decimal,
    parse_exact_decimal,
)


def _binary_entropy(p: Decimal) -> Decimal:
    """Exact Decimal binary entropy H(p) in nats for probe-selection ranking."""
    if p <= Decimal("0") or p >= Decimal("1"):
        return Decimal("0")
    one = Decimal("1")
    with localcontext() as ctx:
        ctx.prec = 30
        return -(p * p.ln() + (one - p) * (one - p).ln())


def rank_voi_probes(
    graph: MathGraph,
    diagnoses: Sequence[Diagnosis],
    *,
    max_probes: int = 16,
) -> tuple[ProbeCandidate, ...]:
    """Rank candidate cell probes by VoI(v) = delta_H(v) / cost_L3(v) (zero float)."""
    if not diagnoses:
        return ()
    nodes_by_id = {n.node_id: n for n in graph.nodes}
    cell_prob: dict[str, Decimal] = {}
    for diag in diagnoses:
        w = parse_exact_decimal(diag.posterior_weight) or Decimal("0")
        for assump in diag.assumptions:
            if assump.kind == "cell":
                cell_prob[assump.target_id] = cell_prob.get(assump.target_id, Decimal("0")) + w

    scored: list[tuple[Decimal, Decimal, str, Decimal]] = []
    for nid, p_raw in cell_prob.items():
        node = nodes_by_id.get(nid)
        if node is None or node.state == "empty":
            continue
        p = min(Decimal("1"), max(Decimal("0"), p_raw))
        entropy_red = _binary_entropy(p)
        # If top diagnosis puts nearly all mass on this node, resolving it still yields
        # full decision gain (1.0 bit-equivalent baseline for deterministic single-cause errors).
        if entropy_red == Decimal("0") and p > Decimal("0"):
            entropy_red = p
        cost = parse_exact_decimal(node.l3_probe_cost) or Decimal("1")
        if cost <= Decimal("0"):
            cost = Decimal("1")
        with localcontext() as ctx:
            ctx.prec = 30
            voi = (entropy_red / cost).quantize(Decimal("0.000001"))
            ent_q = entropy_red.quantize(Decimal("0.000001"))
        scored.append((voi, ent_q, nid, cost))

    scored.sort(key=lambda t: (-t[0], -t[1], t[2]))
    probes: list[ProbeCandidate] = []
    for prio, (voi, ent_q, nid, cost) in enumerate(scored[:max_probes], start=1):
        node = nodes_by_id[nid]
        probes.append(
            ProbeCandidate(
                node_id=nid,
                address=dict(node.address),
                voi_score=format_decimal(voi),
                entropy_reduction=format_decimal(ent_q),
                probe_cost=format_decimal(cost),
                priority=prio,
            )
        )
    return tuple(probes)


def build_overlay_record(
    *,
    node_id: str,
    address: dict,
    observed_value: str | None,
    verified_value: str | None,
    status: str,
    layer: str = "lib_ir_overlay",
    requires_visual_proof: bool = False,
) -> OverlayRecord:
    """Create an immutable L3 overlay record that never mutates L1 `observed_value`."""
    raw = json.dumps(
        {
            "node_id": node_id,
            "address": address,
            "layer": layer,
            "observed_value": observed_value,
            "verified_value": verified_value,
            "status": status,
        },
        sort_keys=True,
        ensure_ascii=False,
    ).encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()[:16]
    return OverlayRecord(
        overlay_id=f"ovl-{digest}",
        node_id=node_id,
        address=dict(address),
        layer=layer,
        observed_value=observed_value,
        verified_value=verified_value,
        status=status,
        applied_to_observed=False,
        requires_visual_proof=requires_visual_proof or status == "source_arithmetic_defect",
    )
