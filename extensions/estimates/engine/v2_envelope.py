"""Builds W3C PROV-DM DAG, verified Decimal(prec=256) discrepancies, and Coverage Accounting."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from adapters.extensions.base import DomainBlock
from adapters.extensions.coverage import CoverageAccountant
from adapters.extensions.provenance import ProvDagBuilder, classify_discrepancy
from adapters.extensions.structural import parse_decimal_exact

_ARITHMETIC_DISCREPANCY_CODES = frozenset(
    {
        "row_product_mismatch",
        "section_subtotal_mismatch",
        "grand_total_mismatch",
        "vat_mismatch",
        "grand_total_with_vat_mismatch",
        "usn_grand_total_mismatch",
        "usn_compensation_base_mismatch",
        "returnable_subtracted_from_vat_base",
    }
)


def block_addr_key(block: DomainBlock) -> str:
    if block.address and isinstance(block.address.get("ref"), str):
        part = str(block.address.get("part") or f"p{block.page}")
        return f"{part}:{block.address['ref']}"
    return f"p{block.page}:{block.block_id}"


def _derive_verified_discrepancies(
    est: Mapping[str, Any],
    est_addr: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Derives v2 discrepancy records solely from `verification/verifier.py` diagnostics."""
    item_addr_by_row: dict[int, Mapping[str, Any]] = {}
    for item in est.get("items", ()):
        ridx = item.get("row_index")
        if isinstance(ridx, int):
            item_addr_by_row[ridx] = item.get("address") or est_addr

    confidence = Decimal(str(est.get("confidence", 1.0)))
    discrepancies: list[dict[str, Any]] = []
    for note in est.get("validation_notes", ()):
        if not isinstance(note, Mapping) or note.get("severity") != "error":
            continue
        if note.get("code") not in _ARITHMETIC_DISCREPANCY_CODES:
            continue
        actual_raw = note.get("actual")
        expected_raw = note.get("expected")
        actual = parse_decimal_exact(str(actual_raw)) if actual_raw is not None else None
        expected = parse_decimal_exact(str(expected_raw)) if expected_raw is not None else None
        if actual is None and expected is None:
            continue
        ridx = note.get("row_index")
        addr = item_addr_by_row.get(ridx, est_addr) if isinstance(ridx, int) else est_addr
        disc = classify_discrepancy(
            actual,
            expected,
            tolerance=Decimal("0.00"),
            extraction_confidence=confidence,
            cell_state="zero" if actual == 0 else ("present" if actual is not None else "absent"),
            address=addr,
        )
        if disc["discrepancy_class"] != "none":
            discrepancies.append(disc)
    return discrepancies


def populate_estimate_v2_envelope(
    blocks: Sequence[DomainBlock],
    estimates: Sequence[dict[str, Any]],
    *,
    accountant: CoverageAccountant,
    dag: ProvDagBuilder,
    accepted_block_ids: set[str],
    gap_block_ids: set[str],
    ignored_reasons: dict[str, str],
    source_rev: str | None = None,
) -> list[dict[str, Any]]:
    """Populates `accountant` and `dag` in place and returns verified v2 discrepancy records."""
    for block in blocks:
        key = block_addr_key(block)
        if accountant.has_seen(key):
            continue
        if block.block_id in accepted_block_ids:
            accountant.accept(key)
        elif block.block_id in gap_block_ids:
            accountant.gap(key)
        else:
            default_reason = "hidden_layer" if block.visibility in ("hidden", "ocg_off") else "non_content"
            accountant.ignore(key, ignored_reasons.get(block.block_id, default_reason))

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

        discrepancies.extend(_derive_verified_discrepancies(est, est_addr))
    return discrepancies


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
    source_keys = [block_addr_key(b) for b in blocks]
    accountant = CoverageAccountant(source_keys)
    dag = ProvDagBuilder(gate_epoch=gate_epoch, agent="estimates_domain")
    discrepancies = populate_estimate_v2_envelope(
        blocks,
        estimates,
        accountant=accountant,
        dag=dag,
        accepted_block_ids=accepted_block_ids,
        gap_block_ids=gap_block_ids,
        ignored_reasons=ignored_reasons,
        source_rev=source_rev,
    )
    return dag.build(), accountant.finalize(compress=True), discrepancies
