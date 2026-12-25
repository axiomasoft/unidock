"""Composite ProcurementReconcileExtension with transitive `pol_derived_lineage` invalidation."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

from adapters.extensions.base import (
    AgentResolver,
    DomainAnalysisResult,
    DomainDocument,
    DomainModelArtifact,
    DomainModule,
    DomainModuleDescriptor,
    guard_domain_training_cohort,
    with_training_lineage,
)
from adapters.extensions.coverage import CoverageAccountant
from adapters.extensions.provenance import ProvDagBuilder
from adapters.extensions.structural import parse_decimal_exact

from extensions.procurement_reconcile.engine.matcher import (
    DOC_FAMILIES,
    ReconcileItem,
    TwoStageMatcher,
)

_DEFAULT_MODEL_PATH = Path(__file__).resolve().parents[1] / "model.json"


class ProcurementReconcileExtension(DomainModule):
    """Reconciles VOR <-> LSR <-> TZ <-> KS-2 <-> KS-3 <-> KP with fail-closed lineage."""

    def __init__(self, model: DomainModelArtifact | None = None, *, model_path: Path | str | None = None) -> None:
        self.descriptor = DomainModuleDescriptor(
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
        if model is not None:
            self.model = model
        else:
            self.model = DomainModelArtifact.from_json_file(model_path or _DEFAULT_MODEL_PATH)
        self.matcher = TwoStageMatcher(self.model.weights)

    def _parse_block_item(self, doc: DomainDocument, block: Any, bkey: str) -> ReconcileItem | None:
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

    def analyze(
        self,
        document: DomainDocument,
        *,
        agent_resolver: AgentResolver | None = None,
        revoked_revs: frozenset[str] | set[str] = frozenset(),
        gate_epoch: int = 1,
        expected_epoch: int | None = None,
    ) -> DomainAnalysisResult:
        _ = agent_resolver
        source_keys = [f"p{b.page}:{b.block_id}" for b in document.blocks]
        accountant = CoverageAccountant(source_keys)
        dag = ProvDagBuilder(gate_epoch=gate_epoch, agent="procurement_reconcile")

        items_by_type: dict[str, list[ReconcileItem]] = {}
        all_revs: set[str] = set()
        for b, bkey in zip(document.blocks, source_keys):
            if b.visibility in ("hidden", "ocg_off"):
                accountant.ignore(bkey, "hidden_layer")
                continue
            if b.role == "unreadable":
                accountant.gap(bkey)
                continue
            item = self._parse_block_item(document, b, bkey)
            if item is None:
                accountant.ignore(bkey, "non_reconcile_block")
                continue
            items_by_type.setdefault(item.doc_type, []).append(item)
            all_revs.add(item.source_rev)

        # Fail-closed transitive revocation check: if ANY input rev is revoked or epoch stale,
        # invalidate the ENTIRE composite summary with zero partial rows emitted.
        revoked_hits = sorted(all_revs & set(revoked_revs))
        epoch_stale = expected_epoch is not None and gate_epoch != expected_epoch
        if revoked_hits or epoch_stale:
            summary_id = f"reconcile:{document.doc_id}:summary"
            dag.add_entity(summary_id, kind="composite_summary", address={"doc_id": document.doc_id})
            for rev in revoked_hits:
                dag.add_invalidation(summary_id, "rev_revoked", epoch=gate_epoch, source_rev=rev)
            if epoch_stale:
                dag.add_invalidation(summary_id, "gate_epoch_mismatch", epoch=gate_epoch)
            for b, bkey in zip(document.blocks, source_keys):
                if not accountant.has_seen(bkey):
                    accountant.gap(bkey)
            return DomainAnalysisResult(
                module=self.descriptor,
                model_sha=self.model.sha256,
                doc_id=document.doc_id,
                entities=(),
                conflicts=(),
                gaps=({
                    "reason": "transitive_lineage_revoked" if revoked_hits else "gate_epoch_stale",
                    "revoked_revs": revoked_hits,
                    "gate_epoch": gate_epoch,
                },),
                provenance_dag=dag.build(),
                coverage_accounting=accountant.finalize(compress=True),
                invalidated=True,
                stats={
                    "matches_found": 0,
                    "revoked_revs": revoked_hits,
                    "invalidated": True,
                },
            )

        pairs: list[tuple[str, str]] = [
            (str(p[0]).upper(), str(p[1]).upper())
            for p in (self.model.weights.get("doc_pair_priority") or ())
            if len(p) == 2
        ]
        matches: list[dict[str, Any]] = []
        conflicts: list[dict[str, Any]] = []
        matched_keys: set[str] = set()
        lineage_rows: list[dict[str, Any]] = []

        for left_t, right_t in pairs:
            left_items = items_by_type.get(left_t) or ()
            right_items = items_by_type.get(right_t) or ()
            if not left_items or not right_items:
                continue
            for left in left_items:
                cands = self.matcher.stage1_candidates(left, right_items)
                best = self.matcher.comem_rerank(left, cands)
                if best is None:
                    continue
                match_id = f"rec:{left_t}:{left.item_id}:{right_t}:{best.right.item_id}"
                edges = [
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
                dag.add_entity(match_id, kind="reconciliation_match", address=left.address)
                for edge in edges:
                    dag.add_derivation(
                        edge["source_id"],
                        edge["target_id"],
                        edge["role"],
                        edge["address"],
                        source_rev=edge["source_rev"],
                    )
                    lineage_rows.append(edge)
                matched_keys.add(left.block_key)
                matched_keys.add(best.right.block_key)
                matches.append({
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
                })
                if best.discrepancy["discrepancy_class"] != "none":
                    conflicts.append({
                        "kind": "reconciliation_discrepancy",
                        "match_id": match_id,
                        "discrepancy_class": best.discrepancy["discrepancy_class"],
                        "observed_decimal": best.discrepancy["observed_decimal"],
                        "recomputed_decimal": best.discrepancy["recomputed_decimal"],
                        "address": left.address,
                    })

        for b, bkey in zip(document.blocks, source_keys):
            if accountant.has_seen(bkey):
                continue
            if bkey in matched_keys:
                accountant.accept(bkey)
            else:
                accountant.ignore(bkey, "unmatched_candidate")

        return DomainAnalysisResult(
            module=self.descriptor,
            model_sha=self.model.sha256,
            doc_id=document.doc_id,
            entities=tuple(matches),
            conflicts=tuple(conflicts),
            provenance_dag=dag.build(),
            coverage_accounting=accountant.finalize(compress=True),
            stats={
                "matches_found": len(matches),
                "conflicts": len(conflicts),
                "source_revs": sorted(all_revs),
                "lineage_edges": len(lineage_rows),
                "invalidated": False,
            },
        )

    def tune(self, examples: Sequence[Mapping[str, Any]], *, new_version: str) -> DomainModelArtifact:
        """Updates stage thresholds/weights strictly under D15 cohort isolation."""
        guard_domain_training_cohort(examples)
        min_s1 = float(self.model.weights.get("min_stage1_score", 0.15))
        min_cm = float(self.model.weights.get("min_comem_score", 0.25))
        for ex in examples:
            if "min_stage1_score" in ex:
                min_s1 = max(0.0, min(1.0, float(ex["min_stage1_score"])))
            if "min_comem_score" in ex:
                min_cm = max(0.0, min(1.0, float(ex["min_comem_score"])))
        new_weights = with_training_lineage(
            {
                **self.model.weights,
                "min_stage1_score": min_s1,
                "min_comem_score": min_cm,
            },
            examples,
        )
        self.model = DomainModelArtifact.create(
            self.descriptor.family,
            new_version,
            new_weights,
            weights_dir=self.model.weights_dir,
        )
        self.matcher = TwoStageMatcher(self.model.weights)
        return self.model
