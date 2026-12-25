"""Builds W3C PROV-DM DAG, exact Decimal(prec=256) discrepancies, and Coverage Accounting for estimates."""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal, localcontext
from typing import Any

from adapters.extensions.base import DomainBlock
from adapters.extensions.coverage import CoverageAccountant
from adapters.extensions.provenance import (
    ProvDagBuilder,
    classify_discrepancy,
    decimal_context_256,
)
from adapters.extensions.structural import parse_decimal_exact


def _block_addr_key(block: DomainBlock) -> str:
    if block.address and isinstance(block.address.get("ref"), str):
        part = str(block.address.get("part") or f"p{block.page}")
        return f"{part}:{block.address['ref']}"
    return f"p{block.page}:{block.block_id}"


def build_estimate_v2_envelope(
    blocks: Sequence[DomainBlock],
    estimates: Sequence[dict[str, Any]],
    *,
    accepted_block_ids: set[str],
    gap_block_ids: set[str],
    ignored_reasons: dict[str, str],
    gate_epoch: int = 1,
    source_rev: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    """Produces `(provenance_dag, coverage_accounting, discrepancies)` for DomainModule v2."""
    source_keys = [_block_addr_key(b) for b in blocks]
    accountant = CoverageAccountant(source_keys)
    for b, key in zip(blocks, source_keys):
        if b.block_id in accepted_block_ids:
            accountant.accept(key)
        elif b.block_id in gap_block_ids:
            accountant.gap(key)
        else:
            default_reason = "hidden_layer" if b.visibility in ("hidden", "ocg_off") else "non_content"
            accountant.ignore(key, ignored_reasons.get(b.block_id, default_reason))
    coverage = accountant.finalize(compress=True)

    dag = ProvDagBuilder(gate_epoch=gate_epoch, agent="estimates_domain")
    discrepancies: list[dict[str, Any]] = []
    for est in estimates:
        est_id = str(est["estimate_id"])
        est_addr = est.get("source_address") or {"page": est.get("start_page", 1)}
        dag.add_entity(est_id, kind="estimate", source_rev=source_rev, address=est_addr)
        if est.get("tax_rate") is not None:
            tax_id = f"{est_id}:tax_rule"
            dag.add_entity(tax_id, kind="tax_rule", source_rev=source_rev, address=est_addr)
            dag.add_derivation(tax_id, est_id, "tax_rule", est_addr, source_rev=source_rev)

        for item in est.get("items", ()):
            row_id = f"{est_id}:row:{item['row_index']}"
            item_addr = item.get("address") or est_addr
            dag.add_entity(row_id, kind="estimate_item", source_rev=source_rev, address=item_addr)
            dag.add_derivation(f"src:{row_id}", row_id, "primary_value", item_addr, source_rev=source_rev)
            dag.add_derivation(row_id, est_id, "arithmetic_evidence", item_addr, source_rev=source_rev)
            if item.get("unit_multiplier") not in (None, "1"):
                dag.add_derivation(f"unit:{row_id}", row_id, "unit_scale", item_addr, source_rev=source_rev)

            qty = parse_decimal_exact(str(item.get("quantity") or ""))
            price = parse_decimal_exact(str(item.get("unit_price_curr") or ""))
            total = parse_decimal_exact(str(item.get("total_price_curr") or ""))
            if qty is not None and price is not None and total is not None:
                with localcontext(decimal_context_256()):
                    recomp = qty * price
                disc = classify_discrepancy(
                    total,
                    recomp,
                    tolerance=Decimal("0.02"),
                    extraction_confidence=Decimal(str(est.get("confidence", 1.0))),
                    cell_state="zero" if total == 0 else "present",
                    address=item_addr,
                )
                if disc["discrepancy_class"] != "none":
                    discrepancies.append(disc)

    return dag.build(), coverage, discrepancies
