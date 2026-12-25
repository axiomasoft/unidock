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
from decimal import Decimal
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
)
from adapters.extensions.structural import (
    column_type_signature,
    order_pages_structurally,
    parse_decimal_exact,
    signature_similarity,
    table_rows,
)

from extensions.estimates.engine.classify import (
    classify_row_type,
    classify_total_kind,
    detect_calc_method,
    detect_estimate_type,
    extract_after_symbol,
    extract_tax_rate,
    is_resource_row,
    is_returnable_label,
    is_title,
    norm_text,
    update_passport_from_text,
)
from extensions.estimates.engine.columns import (
    build_column_definitions,
    map_by_structure_and_math,
    map_header_row,
)
from extensions.estimates.engine.records import (
    record_item_row,
    record_resource_row,
    record_returnable_row,
    record_section_header,
    record_subtotal,
    record_summary_row,
)
from extensions.estimates.training.classifiers import LinearMultiClassHead, train_estimate_classifiers
from extensions.estimates.verification import (
    VerificationDiagnostic,
    inspect_bim_rim_column_swap,
    verify_estimate,
)

_DEFAULT_MODEL_PATH = Path(__file__).resolve().parents[1] / "model.json"


class EstimateExtension(DomainModule):
    """Estimate extraction engine driven by external `model.json` + structural/Decimal analysis."""

    def __init__(self, model: DomainModelArtifact | None = None, *, model_path: Path | str | None = None) -> None:
        self.descriptor = DomainModuleDescriptor(
            family="estimates_domain",
            version="1",
            rules_version="estimates-d12/4",
            result_schema="estimate-analysis/1",
            narrowing_only=True,
        )
        if model is not None:
            self.model = model
        else:
            self.model = DomainModelArtifact.from_json_file(model_path or _DEFAULT_MODEL_PATH)

    def _heads(self) -> tuple[LinearMultiClassHead, LinearMultiClassHead, LinearMultiClassHead]:
        cw = self.model.weights.get("classifier_weights") or {}
        return (
            LinearMultiClassHead.from_dict(cw.get("column_role_classifier") or {}),
            LinearMultiClassHead.from_dict(cw.get("row_type_classifier") or {}),
            LinearMultiClassHead.from_dict(cw.get("total_kind_classifier") or {}),
        )

    def _new_estimate(
        self,
        ordinal: int,
        title: str,
        page: int,
        address: dict[str, Any] | None,
        conf: float,
    ) -> dict[str, Any]:
        weights = self.model.weights
        est_type = detect_estimate_type(weights, title) if title else None
        est_num = extract_after_symbol(title, "№") if title else None
        passport: dict[str, Any] = {"unit_scale_rub": 1}
        if est_type is not None:
            passport["type"] = est_type
        if est_num is not None:
            passport["estimate_number"] = est_num
        return {
            "estimate_id": f"est_{ordinal}",
            "ordinal": ordinal,
            "estimate_number": est_num,
            "title": title,
            "currency": "RUB",
            "base_year": None,
            "price_level": None,
            "regulatory_base": None,
            "calc_method": detect_calc_method(weights, title) if title else None,
            "tax_regime": None,
            "tax_rate": None,
            "total_amount": None,
            "labor_hours_workers": None,
            "labor_hours_machinists": None,
            "document_number": None,
            "document_date": None,
            "period_start": None,
            "period_end": None,
            "source_sheet_name": None,
            "source_row_start": None,
            "source_row_end": None,
            "source_page_start": page,
            "source_page_end": page,
            "start_page": page,
            "pages": [page],
            "rows_expected": None,
            "rows_extracted": 0,
            "detached_headers_linked": 0,
            "confidence": round(conf, 4),
            "source_address": address,
            "validation_status": "valid",
            "validation_notes": [],
            "passport": passport,
            "columns": [],
            "sections": [],
            "rows": [],
            "items": [],
            "totals": [],
            "work_types": [],
            "attributes": None,
        }

    def _resolve_table(
        self,
        block: Any,
        logical_page: int,
        rows: Sequence[tuple[int, Mapping[int, str]]],
        active_header: tuple[dict[int, str], tuple[str, ...], dict[int, str]] | None,
        col_head: LinearMultiClassHead,
        agent_resolver: AgentResolver | None,
        escalations: list[DomainEscalationRequest],
        gaps: list[dict[str, Any]],
    ) -> tuple[
        dict[int, str],
        int | None,
        dict[int, str],
        list[dict[str, Any]],
        float,
        bool,
        list[VerificationDiagnostic],
        str | None,
        tuple[dict[int, str], tuple[str, ...], dict[int, str]] | None,
    ] | None:
        weights = self.model.weights
        conf_threshold = float(weights.get("confidence_threshold", 0.6))
        sig_threshold = float(weights.get("signature_similarity_threshold", 0.75))
        tolerance = Decimal(str(weights.get("arithmetic_tolerance", "0.01")))
        disambig_cfg: Mapping[str, Sequence[str]] = weights.get("bim_rim_disambiguation") or {}
        verif_policy: Mapping[str, Any] | None = weights.get("verification_policy")

        header_map, header_row, header_texts, conf = map_header_row(
            rows, weights["column_role_tokens"], col_head, conf_threshold
        )
        body_sig = column_type_signature(block.table, skip_rows=(header_row,) if header_row is not None else ())
        linked_detached = False
        swap_diags: list[VerificationDiagnostic] = []
        detected_mode: str | None = None
        custom_keys: dict[int, str] = {}
        col_defs: list[dict[str, Any]] = []

        if header_map:
            header_map, detected_mode, swap_diags = inspect_bim_rim_column_swap(
                rows,
                header_map,
                header_texts,
                disambig_cfg,
                skip_rows=(header_row,) if header_row is not None else (),
                tolerance=Decimal(str((verif_policy or {}).get("line_rounding_tolerance_rub", "0.02"))),
            )
            col_defs, custom_keys = build_column_definitions(
                block.table, header_map, header_texts, f"p{logical_page}:{block.block_id}"
            )
            active_header = (header_map, body_sig, custom_keys)
        elif active_header is not None and signature_similarity(active_header[1], body_sig) >= sig_threshold:
            header_map = active_header[0]
            custom_keys = active_header[2]
            conf = signature_similarity(active_header[1], body_sig)
            linked_detached = True
        else:
            inferred, inferred_conf = map_by_structure_and_math(rows, body_sig, tolerance)
            if inferred and inferred_conf >= conf_threshold:
                header_map = inferred
                conf = inferred_conf
                col_defs, custom_keys = build_column_definitions(
                    block.table, header_map, {}, f"p{logical_page}:{block.block_id}"
                )
                active_header = (header_map, body_sig, custom_keys)
            else:
                esc = DomainEscalationRequest(
                    target_id=f"table:{logical_page}:{block.block_id}",
                    reason="low_confidence_table_mapping",
                    page=logical_page,
                    block_id=block.block_id,
                    confidence=inferred_conf,
                    payload={"signature": list(body_sig), "rows_preview": rows[:3]},
                    address=block.address,
                )
                resolved = agent_resolver(esc) if agent_resolver is not None else None
                if resolved and isinstance(resolved.get("column_map"), dict):
                    header_map = {int(k): str(v) for k, v in resolved["column_map"].items()}
                    conf = float(resolved.get("confidence", 0.9))
                    col_defs, custom_keys = build_column_definitions(
                        block.table, header_map, {}, f"p{logical_page}:{block.block_id}"
                    )
                    active_header = (header_map, body_sig, custom_keys)
                    escalations.append(esc)
                else:
                    escalations.append(esc)
                    gaps.append({
                        "reason": "unresolved_table_header",
                        "page": logical_page,
                        "block_id": block.block_id,
                        "confidence": round(inferred_conf, 4),
                        "address": block.address,
                    })
                    return None

        return (
            header_map,
            header_row,
            custom_keys,
            col_defs,
            conf,
            linked_detached,
            swap_diags,
            detected_mode,
            active_header,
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

        current: dict[str, Any] | None = None
        current_idx = -1
        active_header: tuple[dict[int, str], tuple[str, ...], dict[int, str]] | None = None

        def open_estimate(title: str, page: int, address: dict[str, Any] | None, conf: float) -> dict[str, Any]:
            nonlocal current, current_idx, active_header
            est = self._new_estimate(len(estimates) + 1, title, page, address, conf)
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
                if b.role in ("title", "header") and is_title(weights, b.text):
                    open_estimate(" ".join(b.text.split()), logical_page, b.address, 1.0)
                    continue
                if b.role == "unreadable":
                    gaps.append({
                        "reason": "unreadable_block",
                        "page": logical_page,
                        "block_id": b.block_id,
                        "address": b.address,
                    })
                    continue
                if not b.table:
                    if current is not None:
                        usn, exempt = update_passport_from_text(weights, current, b.text)
                        est_flags[current_idx][0] |= usn
                        est_flags[current_idx][1] |= exempt
                        tax = extract_tax_rate(weights, b.text, b.numbers)
                        if tax is not None:
                            current["tax_rate"] = tax
                            current["passport"]["vat_rate"] = tax
                    continue

                rows = table_rows(b.table)
                resolved = self._resolve_table(
                    b, logical_page, rows, active_header, col_head, agent_resolver, escalations, gaps
                )
                if resolved is None:
                    continue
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
                    open_estimate("", logical_page, b.address, conf)
                assert current is not None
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
                        record_returnable_row(current, label, total_dec, logical_page, src_loc, b.address)
                        continue

                    row_type = classify_row_type(weights, label, mapped_vals, row_head)
                    if row_type in ("section_header", "subsection_header"):
                        record_section_header(
                            weights, current, sec_stack, label, row_type, logical_page, r, src_loc, b.address
                        )
                        continue
                    if row_type == "subtotal" and total_dec is not None:
                        record_subtotal(
                            current, sec_stack, label, total_raw, total_dec, logical_page, r, src_loc, b.address
                        )
                        continue

                    t_kind = classify_total_kind(weights, label, total_head) if (label and total_dec is not None) else None
                    if row_type == "summary_row" or (
                        t_kind is not None
                        and not mapped_vals.get("qty")
                        and not mapped_vals.get("price")
                        and not mapped_vals.get("code")
                    ):
                        record_summary_row(
                            weights, current, est_last_root_total, current_idx, label, total_raw, total_dec, t_kind,
                            logical_page, r, src_loc, b.address,
                        )
                        continue

                    if is_resource_row(weights, label, mapped_vals, has_parent_item=bool(current["items"])):
                        record_resource_row(
                            weights, current, sec_stack, label, mapped_vals, total_dec, unit_aliases,
                            logical_page, r, src_loc, b.address,
                        )
                        continue

                    record_item_row(
                        weights, current, sec_stack, label, mapped_vals, extra_cols, total_dec, unit_aliases,
                        logical_page, r, src_loc, b.address,
                    )

        conflicts: list[dict[str, Any]] = []
        for idx, est in enumerate(estimates):
            v_res = verify_estimate(
                est,
                policy=verif_policy,
                canonical_unit_aliases=unit_aliases,
                extra_diagnostics=est_extra_diags[idx],
                has_usn_marker=est_flags[idx][0],
                has_vat_exempt_marker=est_flags[idx][1],
            )
            est["validation_status"] = v_res["validation_status"]
            est["validation_notes"] = v_res["validation_notes"]
            if v_res["total_amount"] is not None:
                est["total_amount"] = v_res["total_amount"]
            if v_res["tax_regime"] is not None:
                est["tax_regime"] = v_res["tax_regime"]
            if v_res["tax_rate"] is not None:
                est["tax_rate"] = v_res["tax_rate"]
                est["passport"]["vat_rate"] = v_res["tax_rate"]
            for sec in est["sections"]:
                sec_id = sec["section_id"]
                if sec_id in v_res["section_computed"]:
                    sec["computed_subtotal"] = v_res["section_computed"][sec_id]
            conflicts.extend(v_res["conflicts"])

        return DomainAnalysisResult(
            module=self.descriptor,
            model_sha=self.model.sha256,
            doc_id=document.doc_id,
            entities=tuple(estimates),
            conflicts=tuple(conflicts),
            gaps=tuple(gaps),
            escalations=tuple(escalations),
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
            },
        )

    def tune(self, examples: Sequence[Mapping[str, Any]], *, new_version: str) -> DomainModelArtifact:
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

        updated_classifiers = train_estimate_classifiers(
            self.model.weights.get("classifier_weights"),
            examples,
        )
        new_weights = {
            **self.model.weights,
            "column_role_tokens": updated_roles,
            "title_tokens": updated_titles,
            "classifier_weights": updated_classifiers,
        }
        self.model = DomainModelArtifact.create(
            self.descriptor.family,
            new_version,
            new_weights,
            weights_dir=self.model.weights_dir,
        )
        return self.model
