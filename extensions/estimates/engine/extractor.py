"""Detachable Estimate D12 extension operating strictly over DB observations.

Aligned 1:1 with Agelto estimate DB table names and flexible structures (`prc_estimates`,
`prc_estimate_sections`, `prc_estimate_items`, `prc_estimate_resources`, `prc_estimate_totals`,
`prc_estimate_work_types`): zero hardcoded form enums, arbitrary columns (`columns[]` +
`extra_columns`), multi-level section/subsection trees (`sections[]` with `parent_id`, `depth`,
`heading_path`), full ordered row stream (`rows[]`) plus items slice (`items[]`), nested
`resources[]`, hierarchical footer `totals[]` (`amount`, `parent_id`), dynamic `passport` and
`attributes`, 4-level Decimal verification, and "estimate as printed" policy.

Zero hardcoded domain regexes: all lexicons, thresholds, policies, and classifier weights
live in external versioned `model.json` (plus optional per-module trainable `weights_dir`).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.extensions.base import (
    DomainBlock,
    DomainDocument,
    DomainModelArtifact,
    DomainModuleDescriptor,
)
from adapters.extensions.linear_head import LinearMultiClassHead
from adapters.extensions.module_base import BaseDomainModule, TuneOptions, WorkContext
from adapters.extensions.structural import (
    order_pages_structurally,
    parse_decimal_exact,
    table_rows,
)
from adapters.extensions.weights_store import weights_stat_signature

from extensions.estimates.engine.classify import (
    classify_row_type,
    classify_total_kind,
    extract_tax_rate,
    is_resource_row,
    is_returnable_label,
    is_service_sheet,
)
from extensions.estimates.engine.columns import resolve_table
from extensions.estimates.engine.extractor_state import (
    EstimateBuilderState,
    _ActiveHeader,
    _HeadsTuple,
    dispatch_raw_and_smeta,
    fit_estimate_weights,
    process_non_table_block,
)
from extensions.estimates.engine.finalize import finalize_estimates
from extensions.estimates.engine.records import (
    record_item_row,
    record_resource_row,
    record_returnable_row,
    record_section_header,
    record_subtotal,
    record_summary_row,
)
from extensions.estimates.engine.v2_envelope import block_addr_key, populate_estimate_v2_envelope
from extensions.estimates.training.weights import (
    MANIFEST_FILE,
    WEIGHTS_FILE,
    load_classifier_weights,
)

_EXT_ROOT = Path(__file__).resolve().parents[1]


def _is_column_numbering_row(row: Mapping[int, str]) -> bool:
    """Detect GOST/MDS column-numbering banner rows (e.g., 1 | 2 | 3 | 4 | 5)."""
    vals: list[int] = []
    for text in (row[c].strip() for c in sorted(row)):
        if not text:
            continue
        if not text.isascii() or not text.isdigit():
            return False
        n = int(text)
        if not (1 <= n <= 40):
            return False
        vals.append(n)
    if len(vals) < 3:
        return False
    return all(vals[i] < vals[i + 1] for i in range(len(vals) - 1)) and vals[0] <= 2


_ESTIMATES_DESCRIPTOR = DomainModuleDescriptor(
    family="estimates_domain",
    version="1",
    rules_version="estimates_d12_v2",
    result_schema="estimate_result_v1",
    narrowing_only=True,
)


class EstimateExtension(BaseDomainModule):
    """Estimate extraction engine driven by external `model.json` + structural/Decimal analysis."""

    def __init__(self, model: DomainModelArtifact | None = None, *, model_path: Path | str | None = None) -> None:
        super().__init__(
            _ESTIMATES_DESCRIPTOR,
            model=model,
            model_path=model_path,
            package_dir=_EXT_ROOT,
        )
        self._heads_cache_key: tuple[str, str | None, Any] | None = None
        self._heads_cache_val: _HeadsTuple | None = None

    def _on_model_updated(self) -> None:
        self._heads_cache_key = None
        self._heads_cache_val = None

    def _block_key(self, block: DomainBlock) -> str:
        return block_addr_key(block)

    def _heads(self) -> _HeadsTuple:
        wdir_str = self.model.weights_dir
        stat_sig: Any = None
        if wdir_str:
            wdir = Path(wdir_str)
            if (wdir / MANIFEST_FILE).is_file():
                stat_sig = weights_stat_signature(wdir, weights_file=WEIGHTS_FILE, manifest_file=MANIFEST_FILE)
        cache_key = (self.model.sha256, wdir_str, stat_sig)
        if (
            (stat_sig is not None or not (wdir_str and (Path(wdir_str) / MANIFEST_FILE).is_file()))
            and self._heads_cache_key == cache_key
            and self._heads_cache_val is not None
        ):
            return self._heads_cache_val

        cw: Mapping[str, Any] = {}
        if wdir_str and (Path(wdir_str) / MANIFEST_FILE).is_file():
            cw = load_classifier_weights(wdir_str)
        if not cw:
            cw = self.model.weights.get("classifier_weights") or {}
        heads = (
            LinearMultiClassHead.from_dict(cw.get("column_role_classifier") or {}),
            LinearMultiClassHead.from_dict(cw.get("row_type_classifier") or {}),
            LinearMultiClassHead.from_dict(cw.get("total_kind_classifier") or {}),
        )
        self._heads_cache_key = cache_key
        self._heads_cache_val = heads
        return heads

    def _dispatch_raw_and_smeta(self, document: DomainDocument, state: EstimateBuilderState) -> Any:
        return dispatch_raw_and_smeta(document, state)

    def _dispatch_table_row(
        self,
        state: EstimateBuilderState,
        block: DomainBlock,
        logical_page: int,
        r: int,
        row: Mapping[int, str],
        header_map: Mapping[int, str],
        custom_keys: Mapping[int, str],
        effective_sheet: str | None,
    ) -> None:
        if state.current is None:
            raise RuntimeError("missing_active_estimate")
        _, row_head, total_head = state.heads
        mapped_vals = {role: row[c] for c, role in header_map.items() if c in row}
        extra_cols = {ck: row[c] for c, ck in custom_keys.items() if c in row and row[c] != ""}
        label = mapped_vals.get("name", "")
        total_raw = mapped_vals.get("total", "")
        total_dec = parse_decimal_exact(total_raw)
        if not label and total_dec is None and not mapped_vals.get("total_base") and not extra_cols:
            return
        if _is_column_numbering_row(row):
            return

        src_loc = f"page:{logical_page}:block:{block.block_id}:row:{r}"
        sec_stack = state.section_stacks[state.current_idx]
        if label and is_returnable_label(state.weights, label):
            record_returnable_row(
                state.current, label, total_dec, logical_page, src_loc, block.address, source_sheet_name=effective_sheet
            )
            return
        row_type = classify_row_type(state.weights, label, mapped_vals, row_head)
        if row_type in ("section_header", "subsection_header"):
            record_section_header(
                state.weights,
                state.current,
                sec_stack,
                label,
                row_type,
                logical_page,
                r,
                src_loc,
                block.address,
                source_sheet_name=effective_sheet,
            )
            return
        if row_type == "subtotal" and total_dec is not None:
            record_subtotal(
                state.weights,
                state.current,
                sec_stack,
                label,
                total_raw,
                total_dec,
                logical_page,
                r,
                src_loc,
                block.address,
                source_sheet_name=effective_sheet,
            )
            return

        has_inline_rate = extract_tax_rate(state.weights, label, ()) is not None if label else False
        t_kind = (
            classify_total_kind(state.weights, label, total_head, has_rate=has_inline_rate)
            if (label and (total_dec is not None or has_inline_rate))
            else None
        )
        is_summary = row_type == "summary_row" or (
            t_kind is not None
            and not mapped_vals.get("qty")
            and not mapped_vals.get("price")
            and not mapped_vals.get("code")
        )
        if is_summary:
            record_summary_row(
                state.weights,
                state.current,
                state.last_root_total,
                state.current_idx,
                label,
                total_raw,
                total_dec,
                t_kind,
                logical_page,
                r,
                src_loc,
                block.address,
                source_sheet_name=effective_sheet,
            )
            return
        if is_resource_row(state.weights, label, mapped_vals, has_parent_item=bool(state.current["items"])):
            record_resource_row(
                state.weights,
                state.current,
                sec_stack,
                label,
                mapped_vals,
                total_dec,
                state.unit_aliases,
                logical_page,
                r,
                src_loc,
                block.address,
                source_sheet_name=effective_sheet,
            )
            return
        record_item_row(
            state.weights,
            state.current,
            sec_stack,
            label,
            mapped_vals,
            extra_cols,
            total_dec,
            state.unit_aliases,
            logical_page,
            r,
            src_loc,
            block.address,
            row_cells=row,
            header_map=header_map,
            source_sheet_name=effective_sheet,
        )

    def _process_table_block(
        self,
        state: EstimateBuilderState,
        block: DomainBlock,
        logical_page: int,
        sheet_name: str | None,
        work: WorkContext,
    ) -> None:
        if block.table is None:
            raise RuntimeError("expected_table_block")
        if block.address is None:
            state.gaps.append(
                {
                    "reason": "missing_address",
                    "page": logical_page,
                    "block_id": block.block_id,
                    "source_sheet_name": sheet_name,
                }
            )
        rows = table_rows(block.table)
        prev_gap_len = len(state.gaps)
        resolved = resolve_table(
            state.weights,
            block,
            logical_page,
            rows,
            state.active_header,
            state.heads[0],
            work.ctx.agent_resolver,
            state.escalations,
            state.gaps,
        )
        if resolved is None:
            state.gap_block_ids.add(block.block_id)
            if state.current is not None and len(state.gaps) > prev_gap_len:
                state.current["gaps"].extend(state.gaps[prev_gap_len:])
            return
        state.accepted_block_ids.add(block.block_id)
        (
            header_map,
            header_row,
            custom_keys,
            col_defs,
            conf,
            linked_detached,
            swap_diags,
            detected_mode,
            state.active_header,
        ) = resolved
        if state.current is None:
            state.open_estimate("", logical_page, block.address, conf, sheet_name=sheet_name)
        if state.current is None:
            raise RuntimeError("missing_active_estimate")
        if state.current.get("source_sheet_name") is None and sheet_name is not None:
            state.current["source_sheet_name"] = sheet_name
        effective_sheet = sheet_name or state.current.get("source_sheet_name")
        if swap_diags:
            state.extra_diags[state.current_idx].extend(swap_diags)
        if detected_mode is not None and state.current["calc_method"] is None:
            state.current["calc_method"] = detected_mode
        if linked_detached:
            state.current["detached_headers_linked"] += 1
        for cd in col_defs:
            sig_key = (cd["col_key"], cd["col_index"], cd["table_id"])
            if sig_key not in state.seen_cols[state.current_idx]:
                state.seen_cols[state.current_idx].add(sig_key)
                state.current["columns"].append(cd)
        for r, row in rows:
            if header_row is not None and r <= header_row:
                continue
            self._dispatch_table_row(state, block, logical_page, r, row, header_map, custom_keys, effective_sheet)

    def _process_non_table_block(
        self,
        state: EstimateBuilderState,
        block: DomainBlock,
        logical_page: int,
        sheet_name: str | None,
    ) -> None:
        process_non_table_block(state, block, logical_page, sheet_name)

    def extract(self, document: DomainDocument, work: WorkContext) -> None:
        weights = self.model.weights
        ordered_pages, reordered = order_pages_structurally(document.blocks)
        unit_aliases: Mapping[str, Sequence[str]] | None = weights.get("canonical_unit_aliases")
        state = EstimateBuilderState(weights=weights, unit_aliases=unit_aliases, heads=self._heads())
        smeta_res = self._dispatch_raw_and_smeta(document, state)

        for logical_page, _phys_page, page_blocks in ordered_pages:
            if state.current is not None:
                if logical_page not in state.current["pages"]:
                    state.current["pages"].append(logical_page)
                state.current["source_page_end"] = max(state.current["source_page_end"], logical_page)
            for block in page_blocks:
                if block.block_id in smeta_res.consumed_block_ids or block.block_id in state.raw_consumed:
                    continue
                raw_sheet = block.metadata.get("sheet_name") if isinstance(block.metadata, Mapping) else None
                sheet_name = str(raw_sheet) if raw_sheet else None
                if sheet_name and is_service_sheet(weights, sheet_name, block.visibility):
                    state.ignored_reasons[block.block_id] = "service_sheet_excluded"
                    continue
                if block.visibility == "hidden":
                    state.ignored_reasons[block.block_id] = "hidden_block_excluded"
                    continue
                if block.table:
                    self._process_table_block(state, block, logical_page, sheet_name, work)
                else:
                    self._process_non_table_block(state, block, logical_page, sheet_name)

        if smeta_res.orphan_resources and state.estimates and state.estimates[0]["items"]:
            state.estimates[0]["items"][0].setdefault("resources", []).extend(smeta_res.orphan_resources)

        conflicts = finalize_estimates(
            state.estimates,
            state.extra_diags,
            state.flags,
            weights=weights,
            verif_policy=weights.get("verification_policy"),
            unit_aliases=unit_aliases,
            gaps=state.gaps,
            raw_indices=state.raw_indices,
        )
        discrepancies = populate_estimate_v2_envelope(
            document.blocks,
            state.estimates,
            accountant=work.accountant,
            dag=work.dag,
            accepted_block_ids=state.accepted_block_ids,
            gap_block_ids=state.gap_block_ids,
            ignored_reasons=state.ignored_reasons,
            source_rev=document.source_sha,
        )
        work.entities.extend(state.estimates)
        work.conflicts.extend(conflicts)
        work.gaps.extend(state.gaps)
        work.escalations.extend(state.escalations)
        work.stats.update(
            {
                "pages_seen": len(ordered_pages),
                "reordered_pages": reordered,
                "estimates_found": len(state.estimates),
                "total_items": sum(len(e["items"]) for e in state.estimates),
                "total_rows": sum(len(e["rows"]) for e in state.estimates),
                "detached_headers_linked": sum(e["detached_headers_linked"] for e in state.estimates),
                "escalations": len(state.escalations),
                "sections_found": sum(len(e["sections"]) for e in state.estimates),
                "totals_found": sum(len(e["totals"]) for e in state.estimates),
                "discrepancies_v2": len(discrepancies),
                "raw_dispatched": state.raw_dispatched,
                "smeta_ru_sheets": len(smeta_res.consumed_block_ids),
            }
        )

    def _fit_weights(
        self,
        examples: Sequence[Mapping[str, Any]],
        options: TuneOptions,
    ) -> Mapping[str, Any]:
        return fit_estimate_weights(self.model, examples, options)


__all__ = [
    "EstimateBuilderState",
    "EstimateExtension",
    "_ActiveHeader",
    "_HeadsTuple",
]
