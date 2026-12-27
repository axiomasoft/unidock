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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from adapters.extensions.base import (
    DomainBlock,
    DomainDocument,
    DomainEscalationRequest,
    DomainModelArtifact,
    DomainModuleDescriptor,
)
from adapters.extensions.lexers import norm_text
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
    is_title,
    update_passport_from_text,
)
from extensions.estimates.engine.columns import resolve_table
from extensions.estimates.engine.finalize import finalize_estimates
from extensions.estimates.engine.records import (
    new_estimate,
    record_item_row,
    record_resource_row,
    record_returnable_row,
    record_section_header,
    record_subtotal,
    record_summary_row,
)
from extensions.estimates.engine.smeta_ru import extract_smeta_ru_structured
from extensions.estimates.engine.v2_envelope import block_addr_key, populate_estimate_v2_envelope
from extensions.estimates.parsers.dispatcher import default_raw_dispatcher
from extensions.estimates.training.classifiers import train_estimate_classifiers
from extensions.estimates.training.weights import (
    MANIFEST_FILE,
    WEIGHTS_FILE,
    load_classifier_weights,
    save_classifier_weights,
)
from extensions.estimates.verification import VerificationDiagnostic

_EXT_ROOT = Path(__file__).resolve().parents[1]
_ESTIMATES_DESCRIPTOR = DomainModuleDescriptor(
    family="estimates_domain",
    version="1",
    rules_version="estimates_d12_v2",
    result_schema="estimate_result_v1",
    narrowing_only=True,
)
_HeadsTuple = tuple[LinearMultiClassHead, LinearMultiClassHead, LinearMultiClassHead]
_ActiveHeader = tuple[dict[int, str], tuple[str, ...], dict[int, str]]


@dataclass
class EstimateBuilderState:
    """Replaces parallel mutable lists during single-document estimate extraction."""

    weights: Mapping[str, Any]
    unit_aliases: Mapping[str, Sequence[str]] | None
    heads: _HeadsTuple
    estimates: list[dict[str, Any]] = field(default_factory=list)
    extra_diags: list[list[VerificationDiagnostic]] = field(default_factory=list)
    flags: list[list[bool]] = field(default_factory=list)
    section_stacks: list[list[tuple[str, str, int, str]]] = field(default_factory=list)
    seen_cols: list[set[tuple[str, int, str]]] = field(default_factory=list)
    last_root_total: list[str | None] = field(default_factory=list)
    gaps: list[dict[str, Any]] = field(default_factory=list)
    escalations: list[DomainEscalationRequest] = field(default_factory=list)
    accepted_block_ids: set[str] = field(default_factory=set)
    gap_block_ids: set[str] = field(default_factory=set)
    ignored_reasons: dict[str, str] = field(default_factory=dict)
    raw_indices: set[int] = field(default_factory=set)
    raw_consumed: set[str] = field(default_factory=set)
    raw_dispatched: int = 0
    current: dict[str, Any] | None = None
    current_idx: int = -1
    active_header: _ActiveHeader | None = None

    def register_raw_estimate(self, est: dict[str, Any]) -> None:
        self.estimates.append(est)
        self.extra_diags.append([])
        self.flags.append([False, False])
        self.section_stacks.append([])
        self.seen_cols.append(set())
        self.last_root_total.append(None)
        self.raw_indices.add(len(self.estimates) - 1)

    def open_estimate(
        self,
        title: str,
        page: int,
        address: dict[str, Any] | None,
        conf: float,
        sheet_name: str | None = None,
    ) -> dict[str, Any]:
        est = new_estimate(
            self.weights, len(self.estimates) + 1, title, page, address, conf, source_sheet_name=sheet_name
        )
        self.estimates.append(est)
        self.extra_diags.append([])
        self.flags.append([False, False])
        self.section_stacks.append([])
        self.seen_cols.append(set())
        self.last_root_total.append(None)
        self.current = est
        self.current_idx = len(self.estimates) - 1
        self.active_header = None
        if title:
            usn, exempt = update_passport_from_text(self.weights, est, title)
            self.flags[self.current_idx][0] |= usn
            self.flags[self.current_idx][1] |= exempt
        return est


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
        if stat_sig is not None or not (wdir_str and (Path(wdir_str) / MANIFEST_FILE).is_file()):
            if self._heads_cache_key == cache_key and self._heads_cache_val is not None:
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
        smeta_res = extract_smeta_ru_structured(document.blocks, state.weights, state.unit_aliases, start_ordinal=1)
        for s_est in smeta_res.estimates:
            state.register_raw_estimate(s_est)
        state.accepted_block_ids.update(smeta_res.consumed_block_ids)
        state.gaps.extend(smeta_res.gaps)

        dispatcher = default_raw_dispatcher()
        for block in document.blocks:
            if block.block_id in smeta_res.consumed_block_ids:
                continue
            dispatched = dispatcher.dispatch(block, state.weights, state.unit_aliases, start_ordinal=len(state.estimates) + 1)
            if dispatched is None:
                continue
            state.raw_consumed.add(block.block_id)
            state.raw_dispatched += 1
            if dispatched.estimates:
                state.accepted_block_ids.add(block.block_id)
                for r_est in dispatched.estimates:
                    state.register_raw_estimate(r_est)
            else:
                state.gap_block_ids.add(block.block_id)
            state.gaps.extend(dispatched.gaps)
        return smeta_res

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
        assert state.current is not None
        _, row_head, total_head = state.heads
        mapped_vals = {role: row[c] for c, role in header_map.items() if c in row}
        extra_cols = {ck: row[c] for c, ck in custom_keys.items() if c in row and row[c] != ""}
        label = mapped_vals.get("name", "")
        total_raw = mapped_vals.get("total", "")
        total_dec = parse_decimal_exact(total_raw)
        if not label and total_dec is None and not mapped_vals.get("total_base") and not extra_cols:
            return

        src_loc = f"page:{logical_page}:block:{block.block_id}:row:{r}"
        sec_stack = state.section_stacks[state.current_idx]
        if label and is_returnable_label(state.weights, label):
            record_returnable_row(state.current, label, total_dec, logical_page, src_loc, block.address, source_sheet_name=effective_sheet)
            return
        row_type = classify_row_type(state.weights, label, mapped_vals, row_head)
        if row_type in ("section_header", "subsection_header"):
            record_section_header(state.weights, state.current, sec_stack, label, row_type, logical_page, r, src_loc, block.address, source_sheet_name=effective_sheet)
            return
        if row_type == "subtotal" and total_dec is not None:
            record_subtotal(state.weights, state.current, sec_stack, label, total_raw, total_dec, logical_page, r, src_loc, block.address, source_sheet_name=effective_sheet)
            return

        has_inline_rate = extract_tax_rate(state.weights, label, ()) is not None if label else False
        t_kind = classify_total_kind(state.weights, label, total_head, has_rate=has_inline_rate) if (label and (total_dec is not None or has_inline_rate)) else None
        is_summary = row_type == "summary_row" or (t_kind is not None and not mapped_vals.get("qty") and not mapped_vals.get("price") and not mapped_vals.get("code"))
        if is_summary:
            record_summary_row(state.weights, state.current, state.last_root_total, state.current_idx, label, total_raw, total_dec, t_kind, logical_page, r, src_loc, block.address, source_sheet_name=effective_sheet)
            return
        if is_resource_row(state.weights, label, mapped_vals, has_parent_item=bool(state.current["items"])):
            record_resource_row(state.weights, state.current, sec_stack, label, mapped_vals, total_dec, state.unit_aliases, logical_page, r, src_loc, block.address, source_sheet_name=effective_sheet)
            return
        record_item_row(
            state.weights, state.current, sec_stack, label, mapped_vals, extra_cols, total_dec, state.unit_aliases,
            logical_page, r, src_loc, block.address, row_cells=row, header_map=header_map, source_sheet_name=effective_sheet,
        )

    def _process_table_block(
        self,
        state: EstimateBuilderState,
        block: DomainBlock,
        logical_page: int,
        sheet_name: str | None,
        work: WorkContext,
    ) -> None:
        assert block.table is not None
        if block.address is None:
            state.gaps.append({"reason": "missing_address", "page": logical_page, "block_id": block.block_id, "source_sheet_name": sheet_name})
        rows = table_rows(block.table)
        prev_gap_len = len(state.gaps)
        resolved = resolve_table(
            state.weights, block, logical_page, rows, state.active_header, state.heads[0], work.ctx.agent_resolver, state.escalations, state.gaps
        )
        if resolved is None:
            state.gap_block_ids.add(block.block_id)
            if state.current is not None and len(state.gaps) > prev_gap_len:
                state.current["gaps"].extend(state.gaps[prev_gap_len:])
            return
        state.accepted_block_ids.add(block.block_id)
        header_map, header_row, custom_keys, col_defs, conf, linked_detached, swap_diags, detected_mode, state.active_header = resolved
        if state.current is None:
            state.open_estimate("", logical_page, block.address, conf, sheet_name=sheet_name)
        assert state.current is not None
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
        if block.role in ("title", "header") and is_title(state.weights, block.text):
            state.accepted_block_ids.add(block.block_id)
            if block.address is None:
                state.gaps.append({"reason": "missing_address", "page": logical_page, "block_id": block.block_id, "source_sheet_name": sheet_name})
            state.open_estimate(" ".join(block.text.split()), logical_page, block.address, 1.0, sheet_name=sheet_name)
            return
        if block.role == "unreadable":
            state.gap_block_ids.add(block.block_id)
            gap_rec = {"reason": "unreadable_block", "page": logical_page, "block_id": block.block_id, "source_sheet_name": sheet_name, "address": block.address}
            state.gaps.append(gap_rec)
            if state.current is not None:
                state.current["gaps"].append(gap_rec)
            return
        if state.current is None:
            state.ignored_reasons[block.block_id] = "preamble_text"
            return
        if state.current.get("source_sheet_name") is None and sheet_name is not None:
            state.current["source_sheet_name"] = sheet_name
        usn, exempt = update_passport_from_text(state.weights, state.current, block.text)
        state.flags[state.current_idx][0] |= usn
        state.flags[state.current_idx][1] |= exempt
        tax = extract_tax_rate(state.weights, block.text, block.numbers)
        if tax is not None:
            state.current["tax_rate"] = tax
            state.current["passport"]["vat_rate"] = tax
            state.accepted_block_ids.add(block.block_id)
        else:
            state.ignored_reasons[block.block_id] = "non_table_context"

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
        work.stats.update({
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
        })

    def _fit_weights(
        self,
        examples: Sequence[Mapping[str, Any]],
        options: TuneOptions,
    ) -> Mapping[str, Any]:
        updated_roles: dict[str, list[str]] = {
            role: list(vals) for role, vals in self.model.weights["column_role_tokens"].items()
        }
        updated_titles = list(self.model.weights["title_tokens"])
        for ex in examples:
            for role, token in ex.get("column_role_tokens", {}).items():
                if role in updated_roles:
                    norm = norm_text(str(token))
                    if norm and norm not in updated_roles[role]:
                        updated_roles[role].append(norm)
            for title in ex.get("title_tokens", ()):
                norm = norm_text(str(title))
                if norm and norm not in updated_titles:
                    updated_titles.append(norm)

        base_cw = self.model.weights.get("classifier_weights")
        if self.model.weights_dir and (Path(self.model.weights_dir) / MANIFEST_FILE).is_file():
            base_cw = load_classifier_weights(self.model.weights_dir)
        updated_classifiers = train_estimate_classifiers(base_cw, examples)
        stored_cw = updated_classifiers
        if options.weights_dir is not None:
            save_classifier_weights(options.weights_dir, updated_classifiers)
            stored_cw = {
                name: {"classes": list(head["classes"]), "bias": {}, "tokens": {}, "features": {}}
                for name, head in updated_classifiers.items()
            }
        return {
            **self.model.weights,
            "column_role_tokens": updated_roles,
            "title_tokens": updated_titles,
            "classifier_weights": stored_cw,
        }
