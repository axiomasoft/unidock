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
    AgentResolver,
    DomainAnalysisResult,
    DomainDocument,
    DomainEscalationRequest,
    DomainModelArtifact,
    DomainModule,
    DomainModuleDescriptor,
    guard_domain_training_cohort,
    with_training_lineage,
)
from adapters.extensions.structural import (
    order_pages_structurally,
    parse_decimal_exact,
    table_rows,
)

from extensions.estimates.engine.classify import (
    classify_row_type,
    classify_total_kind,
    extract_tax_rate,
    is_resource_row,
    is_returnable_label,
    is_service_sheet,
    is_title,
    norm_text,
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
from extensions.estimates.engine.v2_envelope import build_estimate_v2_envelope
from extensions.estimates.parsers.dispatcher import default_raw_dispatcher
from extensions.estimates.training.classifiers import LinearMultiClassHead, train_estimate_classifiers
from extensions.estimates.training.weights import (
    MANIFEST_FILE,
    load_classifier_weights,
    save_classifier_weights,
)
from extensions.estimates.verification import VerificationDiagnostic

_DEFAULT_MODEL_PATH = Path(__file__).resolve().parents[1] / "model.json"


class EstimateExtension(DomainModule):
    """Estimate extraction engine driven by external `model.json` + structural/Decimal analysis."""

    def __init__(self, model: DomainModelArtifact | None = None, *, model_path: Path | str | None = None) -> None:
        self.descriptor = DomainModuleDescriptor(
            family="estimates_domain",
            version="1",
            rules_version="estimates_d12_v2",
            result_schema="estimate_result_v1",
            narrowing_only=True,
        )
        if model is not None:
            self.model = model
        else:
            self.model = DomainModelArtifact.from_json_file(model_path or _DEFAULT_MODEL_PATH)

    def _heads(self) -> tuple[LinearMultiClassHead, LinearMultiClassHead, LinearMultiClassHead]:
        cw: Mapping[str, Any] = {}
        if self.model.weights_dir:
            wdir = Path(self.model.weights_dir)
            if (wdir / MANIFEST_FILE).is_file():
                cw = load_classifier_weights(wdir)
        if not cw:
            cw = self.model.weights.get("classifier_weights") or {}
        return (
            LinearMultiClassHead.from_dict(cw.get("column_role_classifier") or {}),
            LinearMultiClassHead.from_dict(cw.get("row_type_classifier") or {}),
            LinearMultiClassHead.from_dict(cw.get("total_kind_classifier") or {}),
        )

    def analyze(
        self,
        document: DomainDocument,
        *,
        agent_resolver: AgentResolver | None = None,
    ) -> DomainAnalysisResult:
        weights = self.model.weights
        ordered_pages, reordered = order_pages_structurally(document.blocks)
        unit_aliases: Mapping[str, Sequence[str]] | None = weights.get("canonical_unit_aliases")
        verif_policy: Mapping[str, Any] | None = weights.get("verification_policy")
        col_head, row_head, total_head = self._heads()

        estimates: list[dict[str, Any]] = []
        est_extra_diags: list[list[VerificationDiagnostic]] = []
        est_flags: list[list[bool]] = []
        est_section_stacks: list[list[tuple[str, str, int, str]]] = []
        est_seen_cols: list[set[tuple[str, int, str]]] = []
        est_last_root_total: list[str | None] = []
        gaps: list[dict[str, Any]] = []
        escalations: list[DomainEscalationRequest] = []
        accepted_block_ids: set[str] = set()
        gap_block_ids: set[str] = set()
        ignored_reasons: dict[str, str] = {}
        raw_indices: set[int] = set()
        raw_dispatched = 0

        smeta_res = extract_smeta_ru_structured(document.blocks, weights, unit_aliases, start_ordinal=1)
        for s_est in smeta_res.estimates:
            estimates.append(s_est)
            est_extra_diags.append([])
            est_flags.append([False, False])
            est_section_stacks.append([])
            est_seen_cols.append(set())
            est_last_root_total.append(None)
            raw_indices.add(len(estimates) - 1)
        accepted_block_ids.update(smeta_res.consumed_block_ids)
        gaps.extend(smeta_res.gaps)

        dispatcher = default_raw_dispatcher()
        raw_consumed: set[str] = set()
        for b in document.blocks:
            if b.block_id in smeta_res.consumed_block_ids:
                continue
            dispatched = dispatcher.dispatch(b, weights, unit_aliases, start_ordinal=len(estimates) + 1)
            if dispatched is None:
                continue
            raw_consumed.add(b.block_id)
            raw_dispatched += 1
            if dispatched.estimates:
                accepted_block_ids.add(b.block_id)
                for r_est in dispatched.estimates:
                    estimates.append(r_est)
                    est_extra_diags.append([])
                    est_flags.append([False, False])
                    est_section_stacks.append([])
                    est_seen_cols.append(set())
                    est_last_root_total.append(None)
                    raw_indices.add(len(estimates) - 1)
            else:
                gap_block_ids.add(b.block_id)
            gaps.extend(dispatched.gaps)

        current: dict[str, Any] | None = None
        current_idx = -1
        active_header: tuple[dict[int, str], tuple[str, ...], dict[int, str]] | None = None

        def open_estimate(
            title: str,
            page: int,
            address: dict[str, Any] | None,
            conf: float,
            sheet_name: str | None = None,
        ) -> dict[str, Any]:
            nonlocal current, current_idx, active_header
            est = new_estimate(
                weights, len(estimates) + 1, title, page, address, conf, source_sheet_name=sheet_name
            )
            estimates.append(est)
            est_extra_diags.append([])
            est_flags.append([False, False])
            est_section_stacks.append([])
            est_seen_cols.append(set())
            est_last_root_total.append(None)
            current = est
            current_idx = len(estimates) - 1
            active_header = None
            if title:
                usn, exempt = update_passport_from_text(weights, est, title)
                est_flags[current_idx][0] |= usn
                est_flags[current_idx][1] |= exempt
            return est

        for logical_page, _phys_page, page_blocks in ordered_pages:
            if current is not None:
                if logical_page not in current["pages"]:
                    current["pages"].append(logical_page)
                current["source_page_end"] = max(current["source_page_end"], logical_page)

            for b in page_blocks:
                if b.block_id in smeta_res.consumed_block_ids or b.block_id in raw_consumed:
                    continue
                raw_sheet = b.metadata.get("sheet_name") if isinstance(b.metadata, Mapping) else None
                sheet_name = str(raw_sheet) if raw_sheet else None
                if sheet_name and is_service_sheet(weights, sheet_name, b.visibility):
                    ignored_reasons[b.block_id] = "service_sheet_excluded"
                    continue
                if b.role in ("title", "header") and is_title(weights, b.text):
                    accepted_block_ids.add(b.block_id)
                    if b.address is None:
                        gaps.append({"reason": "missing_address", "page": logical_page, "block_id": b.block_id, "source_sheet_name": sheet_name})
                    open_estimate(" ".join(b.text.split()), logical_page, b.address, 1.0, sheet_name=sheet_name)
                    continue
                if b.role == "unreadable":
                    gap_block_ids.add(b.block_id)
                    gap_rec = {
                        "reason": "unreadable_block",
                        "page": logical_page,
                        "block_id": b.block_id,
                        "source_sheet_name": sheet_name,
                        "address": b.address,
                    }
                    gaps.append(gap_rec)
                    if current is not None:
                        current["gaps"].append(gap_rec)
                    continue
                if not b.table:
                    if current is not None:
                        if current.get("source_sheet_name") is None and sheet_name is not None:
                            current["source_sheet_name"] = sheet_name
                        usn, exempt = update_passport_from_text(weights, current, b.text)
                        est_flags[current_idx][0] |= usn
                        est_flags[current_idx][1] |= exempt
                        tax = extract_tax_rate(weights, b.text, b.numbers)
                        if tax is not None:
                            current["tax_rate"] = tax
                            current["passport"]["vat_rate"] = tax
                            accepted_block_ids.add(b.block_id)
                        else:
                            ignored_reasons[b.block_id] = "non_table_context"
                    else:
                        ignored_reasons[b.block_id] = "preamble_text"
                    continue

                if b.address is None:
                    gaps.append({"reason": "missing_address", "page": logical_page, "block_id": b.block_id, "source_sheet_name": sheet_name})
                rows = table_rows(b.table)
                prev_gap_len = len(gaps)
                resolved = resolve_table(
                    weights, b, logical_page, rows, active_header, col_head, agent_resolver, escalations, gaps
                )
                if resolved is None:
                    gap_block_ids.add(b.block_id)
                    if current is not None and len(gaps) > prev_gap_len:
                        current["gaps"].extend(gaps[prev_gap_len:])
                    continue
                accepted_block_ids.add(b.block_id)
                (
                    header_map,
                    header_row,
                    custom_keys,
                    col_defs,
                    conf,
                    linked_detached,
                    swap_diags,
                    detected_mode,
                    active_header,
                ) = resolved

                if current is None:
                    open_estimate("", logical_page, b.address, conf, sheet_name=sheet_name)
                assert current is not None
                if current.get("source_sheet_name") is None and sheet_name is not None:
                    current["source_sheet_name"] = sheet_name
                effective_sheet = sheet_name or current.get("source_sheet_name")
                if swap_diags:
                    est_extra_diags[current_idx].extend(swap_diags)
                if detected_mode is not None and current["calc_method"] is None:
                    current["calc_method"] = detected_mode
                if linked_detached:
                    current["detached_headers_linked"] += 1
                for cd in col_defs:
                    sig_key = (cd["col_key"], cd["col_index"], cd["table_id"])
                    if sig_key not in est_seen_cols[current_idx]:
                        est_seen_cols[current_idx].add(sig_key)
                        current["columns"].append(cd)

                sec_stack = est_section_stacks[current_idx]
                for r, row in rows:
                    if header_row is not None and r <= header_row:
                        continue
                    mapped_vals = {role: row[c] for c, role in header_map.items() if c in row}
                    extra_cols = {ck: row[c] for c, ck in custom_keys.items() if c in row and row[c] != ""}
                    label = mapped_vals.get("name", "")
                    total_raw = mapped_vals.get("total", "")
                    total_dec = parse_decimal_exact(total_raw)
                    if not label and total_dec is None and not mapped_vals.get("total_base") and not extra_cols:
                        continue

                    src_loc = f"page:{logical_page}:block:{b.block_id}:row:{r}"
                    if label and is_returnable_label(weights, label):
                        record_returnable_row(current, label, total_dec, logical_page, src_loc, b.address, source_sheet_name=effective_sheet)
                        continue

                    row_type = classify_row_type(weights, label, mapped_vals, row_head)
                    if row_type in ("section_header", "subsection_header"):
                        record_section_header(
                            weights, current, sec_stack, label, row_type, logical_page, r, src_loc, b.address,
                            source_sheet_name=effective_sheet,
                        )
                        continue
                    if row_type == "subtotal" and total_dec is not None:
                        record_subtotal(
                            weights, current, sec_stack, label, total_raw, total_dec, logical_page, r, src_loc, b.address,
                            source_sheet_name=effective_sheet,
                        )
                        continue

                    has_inline_rate = extract_tax_rate(weights, label, ()) is not None if label else False
                    t_kind = (
                        classify_total_kind(weights, label, total_head, has_rate=has_inline_rate)
                        if (label and (total_dec is not None or has_inline_rate))
                        else None
                    )
                    if row_type == "summary_row" or (
                        t_kind is not None
                        and not mapped_vals.get("qty")
                        and not mapped_vals.get("price")
                        and not mapped_vals.get("code")
                    ):
                        record_summary_row(
                            weights, current, est_last_root_total, current_idx, label, total_raw, total_dec, t_kind,
                            logical_page, r, src_loc, b.address, source_sheet_name=effective_sheet,
                        )
                        continue

                    if is_resource_row(weights, label, mapped_vals, has_parent_item=bool(current["items"])):
                        record_resource_row(
                            weights, current, sec_stack, label, mapped_vals, total_dec, unit_aliases,
                            logical_page, r, src_loc, b.address, source_sheet_name=effective_sheet,
                        )
                        continue

                    record_item_row(
                        weights, current, sec_stack, label, mapped_vals, extra_cols, total_dec, unit_aliases,
                        logical_page, r, src_loc, b.address,
                        row_cells=row, header_map=header_map, source_sheet_name=effective_sheet,
                    )

        if smeta_res.orphan_resources and estimates:
            for res in smeta_res.orphan_resources:
                if estimates[0]["items"]:
                    estimates[0]["items"][0].setdefault("resources", []).append(res)

        conflicts = finalize_estimates(
            estimates,
            est_extra_diags,
            est_flags,
            weights=weights,
            verif_policy=verif_policy,
            unit_aliases=unit_aliases,
            gaps=gaps,
            raw_indices=raw_indices,
        )

        prov_dag, cov_acc, discrepancies = build_estimate_v2_envelope(
            document.blocks,
            estimates,
            accepted_block_ids=accepted_block_ids,
            gap_block_ids=gap_block_ids,
            ignored_reasons=ignored_reasons,
            source_rev=document.source_sha,
        )
        return DomainAnalysisResult(
            module=self.descriptor,
            model_sha=self.model.sha256,
            doc_id=document.doc_id,
            entities=tuple(estimates),
            conflicts=tuple(conflicts),
            gaps=tuple(gaps),
            escalations=tuple(escalations),
            provenance_dag=prov_dag,
            coverage_accounting=cov_acc,
            stats={
                "pages_seen": len(ordered_pages),
                "reordered_pages": reordered,
                "estimates_found": len(estimates),
                "total_items": sum(len(e["items"]) for e in estimates),
                "total_rows": sum(len(e["rows"]) for e in estimates),
                "detached_headers_linked": sum(e["detached_headers_linked"] for e in estimates),
                "escalations": len(escalations),
                "sections_found": sum(len(e["sections"]) for e in estimates),
                "totals_found": sum(len(e["totals"]) for e in estimates),
                "discrepancies_v2": len(discrepancies),
                "raw_dispatched": raw_dispatched,
                "smeta_ru_sheets": len(smeta_res.consumed_block_ids),
            },
        )

    def tune(
        self,
        examples: Sequence[Mapping[str, Any]],
        *,
        new_version: str,
        weights_dir: Path | str | None = None,
    ) -> DomainModelArtifact:
        """Updates external `model.json` tokens and trains linear classifiers under D15 cohort guard."""
        guard_domain_training_cohort(examples)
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
        target_weights_dir = str(weights_dir) if weights_dir is not None else self.model.weights_dir
        stored_cw = updated_classifiers
        if weights_dir is not None:
            save_classifier_weights(weights_dir, updated_classifiers)
            stored_cw = {
                name: {"classes": list(head["classes"]), "bias": {}, "tokens": {}, "features": {}}
                for name, head in updated_classifiers.items()
            }
        new_weights = with_training_lineage(
            {
                **self.model.weights,
                "column_role_tokens": updated_roles,
                "title_tokens": updated_titles,
                "classifier_weights": stored_cw,
            },
            examples,
        )
        self.model = DomainModelArtifact.create(
            self.descriptor.family,
            new_version,
            new_weights,
            weights_dir=target_weights_dir,
        )
        return self.model
