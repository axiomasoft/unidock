"""Composite ProcurementReconcileExtension with transitive `pol_derived_lineage` invalidation."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

from adapters.extensions.base import (
    DomainBlock,
    DomainDocument,
    DomainModelArtifact,
    DomainModuleDescriptor,
)
from adapters.extensions.module_base import BaseDomainModule, TuneOptions, WorkContext
from adapters.extensions.structural import parse_decimal_exact

from extensions.procurement_reconcile.engine.matcher import (
    DOC_FAMILIES,
    CandidateMatch,
    ReconcileItem,
    TwoStageMatcher,
)

_EXT_ROOT = Path(__file__).resolve().parents[1]

_RECONCILE_DESCRIPTOR = DomainModuleDescriptor(
    family="procurement_reconcile",
    version="2",
    rules_version="reconcile_v2",
    result_schema="procurement_reconcile_v2",
    narrowing_only=True,
    contract_version="domain-module/2",
    allow_corpus_scan=False,
    max_input_scope="explicit_rev_list_only",
    rss_limit_mib=256,
)


class ProcurementReconcileExtension(BaseDomainModule):
    """Reconciles VOR <-> LSR <-> TZ <-> KS-2 <-> KS-3 <-> KP with fail-closed lineage."""

    def __init__(self, model: DomainModelArtifact | None = None, *, model_path: Path | str | None = None) -> None:
        super().__init__(
            _RECONCILE_DESCRIPTOR,
            model=model,
            model_path=model_path,
            package_dir=_EXT_ROOT,
        )
        self.matcher = TwoStageMatcher(self.model.weights)

    def _on_model_updated(self) -> None:
        self.matcher = TwoStageMatcher(self.model.weights)

    def _invalidated_stats(self) -> dict[str, Any]:
        return {"matches_found": 0}

    def _parse_block_item(self, doc: DomainDocument, block: DomainBlock, bkey: str) -> ReconcileItem | None:
        meta = block.metadata or {}
        doc_type = str(meta.get("doc_type") or "").upper()
        if doc_type not in DOC_FAMILIES:
            return None
        source_rev = str(meta.get("source_rev") or doc.source_sha or doc.doc_id)
        qty_raw = meta.get("quantity")
        amt_raw = meta.get("amount")
        qty = Decimal(str(qty_raw)) if qty_raw is not None else parse_decimal_exact(str(meta.get("qty_text") or ""))
        amt = Decimal(str(amt_raw)) if amt_raw is not None else parse_decimal_exact(str(meta.get("amt_text") or ""))
        nums = [n.value for n in block.numbers]
        if qty is not None and qty not in nums:
            nums.append(qty)
        if amt is not None and amt not in nums:
            nums.append(amt)
        return self.matcher.build_item(
            item_id=str(meta.get("item_id") or block.block_id),
            doc_type=doc_type,
            source_rev=source_rev,
            text=block.text,
            unit=meta.get("unit"),
            quantity=qty,
            amount=amt,
            address=block.address or {"part": f"p{block.page}", "ref": block.block_id},
            block_key=bkey,
            numeric_values=nums,
        )

    def _collect_items(
        self,
        document: DomainDocument,
        work: WorkContext,
    ) -> tuple[dict[str, list[ReconcileItem]], set[str]]:
        items_by_type: dict[str, list[ReconcileItem]] = {}
        all_revs: set[str] = set()
        for block, bkey in work.iter_visible_blocks():
            item = self._parse_block_item(document, block, bkey)
            if item is None:
                work.ignore_block(bkey, "non_reconcile_block")
                continue
            items_by_type.setdefault(item.doc_type, []).append(item)
            all_revs.add(item.source_rev)
        return items_by_type, all_revs

    def _record_match(
        self,
        work: WorkContext,
        left_t: str,
        right_t: str,
        best: CandidateMatch,
        matched_keys: set[str],
    ) -> int:
        left = best.left
        match_id = f"rec:{left_t}:{left.item_id}:{right_t}:{best.right.item_id}"
        edges: list[dict[str, Any]] = [
            {
                "source_id": left.block_key,
                "target_id": match_id,
                "role": "reconciliation_input",
                "source_rev": left.source_rev,
                "address": left.address,
            },
            {
                "source_id": best.right.block_key,
                "target_id": match_id,
                "role": "reconciliation_input",
                "source_rev": best.right.source_rev,
                "address": best.right.address,
            },
        ]
        work.dag.add_entity(match_id, kind="reconciliation_match", address=left.address)
        for edge in edges:
            work.dag.add_derivation(
                edge["source_id"],
                edge["target_id"],
                edge["role"],
                edge["address"],
                source_rev=edge["source_rev"],
            )
        matched_keys.add(left.block_key)
        matched_keys.add(best.right.block_key)
        work.entities.append(
            {
                "match_id": match_id,
                "left_doc_type": left_t,
                "right_doc_type": right_t,
                "left_item_id": left.item_id,
                "right_item_id": best.right.item_id,
                "left_name": left.text,
                "right_name": best.right.text,
                "stage1_score": best.stage1_score,
                "comem_score": best.comem_score,
                "observed_decimal": best.discrepancy["observed_decimal"],
                "recomputed_decimal": best.discrepancy["recomputed_decimal"],
                "discrepancy_class": best.discrepancy["discrepancy_class"],
                "unit_matched": best.unit_matched,
                "source_revs": sorted({left.source_rev, best.right.source_rev}),
                "lineage_edges": edges,
                "left_address": left.address,
                "right_address": best.right.address,
            }
        )
        if best.discrepancy["discrepancy_class"] != "none":
            work.conflicts.append(
                {
                    "kind": "reconciliation_discrepancy",
                    "match_id": match_id,
                    "discrepancy_class": best.discrepancy["discrepancy_class"],
                    "observed_decimal": best.discrepancy["observed_decimal"],
                    "recomputed_decimal": best.discrepancy["recomputed_decimal"],
                    "address": left.address,
                }
            )
        return len(edges)

    def extract(self, document: DomainDocument, work: WorkContext) -> None:
        items_by_type, all_revs = self._collect_items(document, work)
        pairs = [
            (str(pair[0]).upper(), str(pair[1]).upper())
            for pair in (self.model.weights.get("doc_pair_priority") or ())
            if len(pair) == 2
        ]
        matched_keys: set[str] = set()
        lineage_edges_count = 0
        for left_t, right_t in pairs:
            left_items = items_by_type.get(left_t) or ()
            right_items = items_by_type.get(right_t) or ()
            if not left_items or not right_items:
                continue
            for left in left_items:
                cands = self.matcher.stage1_candidates(left, right_items)
                best = self.matcher.comem_rerank(left, cands)
                if best is not None:
                    lineage_edges_count += self._record_match(work, left_t, right_t, best, matched_keys)

        for bkey in work.source_keys:
            if work.accountant.has_seen(bkey):
                continue
            if bkey in matched_keys:
                work.accept_block(bkey)
            else:
                work.ignore_block(bkey, "unmatched_candidate")

        work.stats.update(
            {
                "matches_found": len(work.entities),
                "conflicts": len(work.conflicts),
                "source_revs": sorted(all_revs),
                "lineage_edges": lineage_edges_count,
                "invalidated": False,
            }
        )

    def _fit_weights(
        self,
        examples: Sequence[Mapping[str, Any]],
        options: TuneOptions,
    ) -> Mapping[str, Any]:
        _ = options
        min_s1 = float(self.model.weights.get("min_stage1_score", 0.15))
        min_cm = float(self.model.weights.get("min_comem_score", 0.25))
        for ex in examples:
            if "min_stage1_score" in ex:
                min_s1 = max(0.0, min(1.0, float(ex["min_stage1_score"])))
            if "min_comem_score" in ex:
                min_cm = max(0.0, min(1.0, float(ex["min_comem_score"])))
        return {
            **self.model.weights,
            "min_stage1_score": min_s1,
            "min_comem_score": min_cm,
        }
