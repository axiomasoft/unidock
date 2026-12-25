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
    discover_arithmetic_triples,
    order_pages_structurally,
    parse_decimal_exact,
    signature_similarity,
    table_rows,
)

from extensions.estimates.training import LinearMultiClassHead, train_estimate_classifiers
from extensions.estimates.units import normalize_unit
from extensions.estimates.verifier import (
    VerificationDiagnostic,
    inspect_bim_rim_column_swap,
    verify_estimate,
)

_DEFAULT_MODEL_PATH = Path(__file__).with_name("model.json")

_COST_BREAKDOWN_ROLES = (
    "ozp_base",
    "ozp_curr",
    "em_base",
    "em_curr",
    "zpm_base",
    "zpm_curr",
    "mat_base",
    "mat_curr",
    "direct_costs_curr",
)

_NR_SP_ROLE_MAP = {
    "fot_curr": "fot_curr",
    "nr_rate": "nr_rate_applied",
    "nr_amount": "nr_amount",
    "sp_rate": "sp_rate_applied",
    "sp_amount": "sp_amount",
}

_KS3_ROLE_MAP = {
    "ks3_from_start": "since_start",
    "ks3_ytd": "since_year_start",
    "ks3_period": "reporting_period",
}

_ROLE_VALUE_META: Mapping[str, tuple[str, str]] = {
    "pos": ("code", "none"),
    "estimate_pos": ("code", "none"),
    "code": ("code", "none"),
    "name": ("text", "none"),
    "unit": ("unit", "none"),
    "qty_per_unit": ("decimal", "none"),
    "qty_coeff": ("decimal", "none"),
    "qty": ("decimal", "none"),
    "qty_formula": ("formula", "none"),
    "price_base": ("decimal", "base"),
    "cost_coeff": ("decimal", "none"),
    "total_base": ("decimal", "base"),
    "index_code": ("code", "none"),
    "index_value": ("index", "none"),
    "price": ("decimal", "current"),
    "total": ("decimal", "current"),
    "labor_hours": ("decimal", "none"),
    "ozp_base": ("decimal", "base"),
    "ozp_curr": ("decimal", "current"),
    "em_base": ("decimal", "base"),
    "em_curr": ("decimal", "current"),
    "zpm_base": ("decimal", "base"),
    "zpm_curr": ("decimal", "current"),
    "mat_base": ("decimal", "base"),
    "mat_curr": ("decimal", "current"),
    "direct_costs_curr": ("decimal", "current"),
    "fot_curr": ("decimal", "current"),
    "nr_rate": ("percent", "current"),
    "nr_amount": ("decimal", "current"),
    "sp_rate": ("percent", "current"),
    "sp_amount": ("decimal", "current"),
    "ks3_from_start": ("decimal", "current"),
    "ks3_ytd": ("decimal", "current"),
    "ks3_period": ("decimal", "current"),
    "vor_project_link": ("text", "none"),
    "work_type_name": ("text", "none"),
}


def _norm(text: str) -> str:
    return " ".join((text or "").split()).casefold().replace("ё", "е")


def _extract_after_symbol(text: str, symbol: str) -> str | None:
    if symbol not in text:
        return None
    tail = text.split(symbol, 1)[1].strip()
    if not tail:
        return None
    token = tail.split()[0].strip(".,;:)(")
    return token or None


def _extract_section_number(title: str) -> str | None:
    parts = (title or "").strip().split()
    if len(parts) < 2:
        return None
    cand = parts[1].strip(".,:;—-")
    if cand and any(ch.isdigit() for ch in cand):
        return cand
    return None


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
        col_head = LinearMultiClassHead.from_dict(cw.get("column_role_classifier") or {})
        row_head = LinearMultiClassHead.from_dict(cw.get("row_type_classifier") or {})
        total_head = LinearMultiClassHead.from_dict(cw.get("total_kind_classifier") or {})
        return col_head, row_head, total_head

    def _match_column_role(self, text: str, role_tokens: Mapping[str, Sequence[str]]) -> str | None:
        low = _norm(text)
        if not low:
            return None
        best_role: str | None = None
        best_len = 0
        for role, tokens in role_tokens.items():
            for tok in tokens:
                nt = _norm(tok)
                if nt and nt in low and len(nt) > best_len:
                    best_role = role
                    best_len = len(nt)
        return best_role

    def _map_header_row(
        self,
        rows: Sequence[tuple[int, Mapping[int, str]]],
        col_head: LinearMultiClassHead,
        conf_threshold: float,
    ) -> tuple[dict[int, str], int | None, dict[int, str], float]:
        role_tokens: Mapping[str, Sequence[str]] = self.model.weights["column_role_tokens"]
        best: tuple[dict[int, str], int | None, dict[int, str], float] = ({}, None, {}, 0.0)
        for r, row in rows:
            mapped: dict[int, str] = {}
            used_roles: set[str] = set()
            for col, text in row.items():
                role = self._match_column_role(text, role_tokens)
                if role is not None and role not in used_roles:
                    mapped[col] = role
                    used_roles.add(role)
                    continue
                if col_head.is_trained():
                    pred, pconf = col_head.predict(text)
                    if pred is not None and pconf >= conf_threshold and pred not in used_roles:
                        mapped[col] = pred
                        used_roles.add(pred)
            has_value_col = bool(used_roles & {"total", "total_base", "ks3_period", "qty"})
            if len(mapped) >= 3 and "name" in used_roles and has_value_col:
                conf = min(1.0, len(mapped) / 5.0)
                if conf > best[3]:
                    best = (mapped, r, dict(row), conf)
        return best

    def _map_by_structure_and_math(
        self,
        rows: Sequence[tuple[int, Mapping[int, str]]],
        sig: Sequence[str],
        tolerance: Decimal,
    ) -> tuple[dict[int, str], float]:
        triples = discover_arithmetic_triples(rows, tolerance=tolerance)
        if not triples:
            return {}, 0.0
        ca, cb, cc, ratio = triples[0]
        if ratio < 0.5:
            return {}, ratio
        mapped: dict[int, str] = {ca: "qty", cb: "price", cc: "total"}
        for idx, kind in enumerate(sig):
            if idx in mapped:
                continue
            if kind == "text" and "name" not in mapped.values():
                mapped[idx] = "name"
            elif kind == "index" and "pos" not in mapped.values():
                mapped[idx] = "pos"
        return mapped, min(0.95, 0.5 + 0.45 * ratio)

    def _build_column_definitions(
        self,
        table: Mapping[str, Any],
        header_map: Mapping[int, str],
        header_texts: Mapping[int, str],
        table_id: str,
    ) -> tuple[list[dict[str, Any]], dict[int, str]]:
        """Produces universal column definitions for ALL table columns (recognized + custom)."""
        ncols = int(table.get("cols", 0))
        all_cols = sorted(set(range(ncols)) | set(header_map.keys()) | set(header_texts.keys()))
        defs: list[dict[str, Any]] = []
        custom_keys: dict[int, str] = {}
        for col in all_cols:
            role = header_map.get(col)
            col_key = role if role is not None else f"col_{col}"
            if role is None:
                custom_keys[col] = col_key
            val_type, price_level = _ROLE_VALUE_META.get(role, ("text", "none")) if role else ("text", "none")
            defs.append({
                "col_key": col_key,
                "col_index": col,
                "col_number": str(col + 1),
                "header_text": header_texts.get(col, ""),
                "role": role,
                "value_type": val_type,
                "price_level": price_level,
                "unit": None,
                "table_id": table_id,
            })
        return defs, custom_keys

    def _is_title(self, text: str) -> bool:
        low = _norm(text)
        return any(_norm(tok) in low for tok in self.model.weights["title_tokens"])

    def _detect_estimate_type(self, text: str) -> str | None:
        low = _norm(text)
        type_tokens: Mapping[str, Sequence[str]] = self.model.weights.get("estimate_type_tokens") or {}
        for est_type, tokens in type_tokens.items():
            if any(_norm(tok) in low for tok in tokens):
                return est_type
        return None

    def _detect_calc_method(self, text: str) -> str | None:
        low = _norm(text)
        method_tokens: Mapping[str, Sequence[str]] = self.model.weights.get("calc_method_tokens") or {}
        for method, tokens in method_tokens.items():
            if any(_norm(tok) in low for tok in tokens):
                return method
        return None

    def _classify_total_kind(self, label: str, total_head: LinearMultiClassHead, has_rate: bool = False) -> str | None:
        low = _norm(label)
        aliases: Mapping[str, Sequence[str]] = self.model.weights.get("total_label_aliases") or {}
        best_kind: str | None = None
        best_len = 0
        for kind, variants in aliases.items():
            for tok in variants:
                nt = _norm(tok)
                if nt and nt in low and len(nt) > best_len:
                    best_kind = kind
                    best_len = len(nt)
        if best_kind is not None:
            return best_kind
        if total_head.is_trained():
            pred, conf = total_head.predict(label, {"has_rate": 1.0 if has_rate else 0.0})
            if pred is not None and conf >= float(self.model.weights.get("confidence_threshold", 0.6)):
                return pred
        return None

    def _classify_resource_type(self, text: str) -> str:
        low = _norm(text)
        res_tokens: Mapping[str, Sequence[str]] = self.model.weights.get("resource_type_tokens") or {}
        for rtype, tokens in res_tokens.items():
            if any(_norm(tok) in low for tok in tokens):
                return rtype
        return "other"

    def _is_resource_row(self, label: str, mapped_vals: Mapping[str, str], has_parent_item: bool) -> bool:
        if not has_parent_item or not label:
            return False
        low = _norm(label)
        code_low = _norm(mapped_vals.get("code", ""))
        row_tokens: Mapping[str, Sequence[str]] = self.model.weights.get("row_type_tokens") or {}
        res_markers = row_tokens.get("resource", ())
        return any(_norm(tok) in low or (code_low and _norm(tok) in code_low) for tok in res_markers)

    def _detect_section_level(self, label: str) -> str | None:
        low = _norm(label)
        row_tokens: Mapping[str, Sequence[str]] = self.model.weights.get("row_type_tokens") or {}
        for tok in row_tokens.get("chapter_header", ()):
            if low.startswith(_norm(tok)):
                return "chapter"
        for tok in row_tokens.get("subsection_header", ()):
            if low.startswith(_norm(tok)):
                return "subsection"
        for tok in row_tokens.get("section_header", ()):
            if low.startswith(_norm(tok)):
                return "section"
        return None

    def _classify_row_type(
        self,
        label: str,
        mapped_vals: Mapping[str, str],
        row_head: LinearMultiClassHead,
    ) -> str:
        low = _norm(label)
        row_tokens: Mapping[str, Sequence[str]] = self.model.weights.get("row_type_tokens") or {}
        summary_tokens: Sequence[str] = self.model.weights.get("summary_row_tokens") or ("итого", "всего")
        total_dec = parse_decimal_exact(mapped_vals.get("total", ""))
        qty_dec = parse_decimal_exact(mapped_vals.get("qty", ""))
        price_dec = parse_decimal_exact(mapped_vals.get("price", ""))
        has_numbers = any(v is not None for v in (total_dec, qty_dec, price_dec))

        if low and any(_norm(tok) in low for tok in row_tokens.get("subtotal", ())):
            return "subtotal"
        if low and any(low.startswith(_norm(tok)) for tok in summary_tokens) and total_dec is not None:
            return "summary_row"
        if low and not has_numbers:
            sec_level = self._detect_section_level(label)
            if sec_level == "subsection":
                return "subsection_header"
            if sec_level in ("chapter", "section"):
                return "section_header"
        if row_head.is_trained():
            feats = {
                "has_qty": 1.0 if qty_dec is not None else 0.0,
                "has_price": 1.0 if price_dec is not None else 0.0,
                "has_total": 1.0 if total_dec is not None else 0.0,
                "has_code": 1.0 if mapped_vals.get("code") else 0.0,
                "is_negative": 1.0 if (total_dec is not None and total_dec < 0) else 0.0,
                "text_only": 1.0 if (bool(low) and not has_numbers) else 0.0,
            }
            pred, conf = row_head.predict(label, feats)
            if pred is not None and conf >= float(self.model.weights.get("confidence_threshold", 0.6)):
                return pred
        return "item"

    def _is_returnable_label(self, text: str) -> bool:
        low = _norm(text)
        row_tokens: Mapping[str, Sequence[str]] = self.model.weights.get("row_type_tokens") or {}
        return any(_norm(tok) in low for tok in row_tokens.get("returnable_row", ()))

    def _is_child_total_label(self, text: str) -> bool:
        low = _norm(text)
        prefixes: Sequence[str] = self.model.weights.get("child_total_prefixes") or ("в том числе", "в т.ч.")
        return any(low.startswith(_norm(p)) for p in prefixes)

    def _is_deductible_label(self, text: str, total_dec: Decimal | None) -> bool:
        low = _norm(text)
        row_tokens: Mapping[str, Sequence[str]] = self.model.weights.get("row_type_tokens") or {}
        if any(_norm(tok) in low for tok in row_tokens.get("deductible_row", ())):
            return True
        return total_dec is not None and total_dec < 0

    def _extract_tax_rate(self, block_text: str, numbers: Sequence[Any]) -> str | None:
        low = _norm(block_text)
        if not any(_norm(tok) in low for tok in self.model.weights["tax_tokens"]):
            return None
        for obs in numbers:
            if obs.unit and "%" in obs.unit:
                return str(obs.value)
        for token in block_text.replace("%", " % ").replace("(", " ").replace(")", " ").split():
            val = parse_decimal_exact(token)
            if val is not None and Decimal("0") <= val <= Decimal("100"):
                return str(val)
        return None

    def _update_passport_from_text(self, est: dict[str, Any], text: str) -> tuple[bool, bool]:
        """Extracts non-regex passport metadata cues from text blocks; returns (usn, vat_exempt)."""
        low = _norm(text)
        ptok: Mapping[str, Sequence[str]] = self.model.weights.get("passport_field_tokens") or {}
        passport: dict[str, Any] = est["passport"]
        if est["estimate_number"] is None and "№" in text:
            num = _extract_after_symbol(text, "№")
            if num:
                est["estimate_number"] = num
                passport["estimate_number"] = num
        if est["calc_method"] is None:
            cm = self._detect_calc_method(text)
            if cm is not None:
                est["calc_method"] = cm
        for field in ("regulatory_base", "regulatory_amendments", "index_letter", "price_level", "generator"):
            if passport.get(field) is None and any(_norm(t) in low for t in ptok.get(field, ())):
                val = " ".join(text.split())
                passport[field] = val
                if field in ("regulatory_base", "price_level") and est.get(field) is None:
                    est[field] = val
        if any(_norm(t) in low for t in ptok.get("scale_thousand", ())):
            passport["unit_scale_rub"] = 1000
        has_usn = any(_norm(t) in low for t in ptok.get("usn_marker", ()))
        has_exempt = any(_norm(t) in low for t in ptok.get("vat_exempt_marker", ()))
        return has_usn, has_exempt

    def analyze(
        self,
        document: DomainDocument,
        *,
        agent_resolver: AgentResolver | None = None,
    ) -> DomainAnalysisResult:
        ordered_pages, reordered = order_pages_structurally(document.blocks)
        conf_threshold = float(self.model.weights.get("confidence_threshold", 0.6))
        sig_threshold = float(self.model.weights.get("signature_similarity_threshold", 0.75))
        tolerance = Decimal(str(self.model.weights.get("arithmetic_tolerance", "0.01")))
        disambig_cfg: Mapping[str, Sequence[str]] = self.model.weights.get("bim_rim_disambiguation") or {}
        unit_aliases: Mapping[str, Sequence[str]] | None = self.model.weights.get("canonical_unit_aliases")
        verif_policy: Mapping[str, Any] | None = self.model.weights.get("verification_policy")
        col_head, row_head, total_head = self._heads()

        estimates: list[dict[str, Any]] = []
        est_extra_diags: list[list[VerificationDiagnostic]] = []
        est_flags: list[list[bool]] = []  # [has_usn_marker, has_vat_exempt_marker]
        # Stack of (section_id, level_tag, depth, title) for multi-level sections/subsections.
        est_section_stacks: list[list[tuple[str, str, int, str]]] = []
        est_seen_cols: list[set[tuple[str, int, str]]] = []
        est_last_root_total: list[str | None] = []
        gaps: list[dict[str, Any]] = []
        escalations: list[DomainEscalationRequest] = []

        current: dict[str, Any] | None = None
        current_idx: int = -1
        # Memory of (header_map, body_sig, custom_keys) for detached headers.
        active_header: tuple[dict[int, str], tuple[str, ...], dict[int, str]] | None = None

        def open_estimate(title: str, page: int, address: dict[str, Any] | None, conf: float) -> dict[str, Any]:
            nonlocal current, current_idx, active_header
            ordinal = len(estimates) + 1
            est_type = self._detect_estimate_type(title) if title else None
            est_num = _extract_after_symbol(title, "№") if title else None
            passport: dict[str, Any] = {"unit_scale_rub": 1}
            if est_type is not None:
                passport["type"] = est_type
            if est_num is not None:
                passport["estimate_number"] = est_num
            est: dict[str, Any] = {
                "estimate_id": f"est_{ordinal}",
                "ordinal": ordinal,
                "estimate_number": est_num,
                "title": title,
                "currency": "RUB",
                "base_year": None,
                "price_level": None,
                "regulatory_base": None,
                "calc_method": self._detect_calc_method(title) if title else None,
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
                usn, exempt = self._update_passport_from_text(est, title)
                est_flags[current_idx][0] |= usn
                est_flags[current_idx][1] |= exempt
            return est

        for logical_page, _phys_page, page_blocks in ordered_pages:
            if current is not None:
                if logical_page not in current["pages"]:
                    current["pages"].append(logical_page)
                current["source_page_end"] = max(current["source_page_end"], logical_page)

            for b in page_blocks:
                if b.role in ("title", "header") and self._is_title(b.text):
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
                        usn, exempt = self._update_passport_from_text(current, b.text)
                        est_flags[current_idx][0] |= usn
                        est_flags[current_idx][1] |= exempt
                        tax = self._extract_tax_rate(b.text, b.numbers)
                        if tax is not None:
                            current["tax_rate"] = tax
                            current["passport"]["vat_rate"] = tax
                    continue

                rows = table_rows(b.table)
                header_map, header_row, header_texts, conf = self._map_header_row(rows, col_head, conf_threshold)
                body_sig = column_type_signature(b.table, skip_rows=(header_row,) if header_row is not None else ())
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
                    col_defs, custom_keys = self._build_column_definitions(
                        b.table, header_map, header_texts, f"p{logical_page}:{b.block_id}"
                    )
                    active_header = (header_map, body_sig, custom_keys)
                elif active_header is not None and signature_similarity(active_header[1], body_sig) >= sig_threshold:
                    header_map = active_header[0]
                    custom_keys = active_header[2]
                    conf = signature_similarity(active_header[1], body_sig)
                    linked_detached = True
                else:
                    inferred, inferred_conf = self._map_by_structure_and_math(rows, body_sig, tolerance)
                    if inferred and inferred_conf >= conf_threshold:
                        header_map = inferred
                        conf = inferred_conf
                        col_defs, custom_keys = self._build_column_definitions(
                            b.table, header_map, {}, f"p{logical_page}:{b.block_id}"
                        )
                        active_header = (header_map, body_sig, custom_keys)
                    else:
                        esc = DomainEscalationRequest(
                            target_id=f"table:{logical_page}:{b.block_id}",
                            reason="low_confidence_table_mapping",
                            page=logical_page,
                            block_id=b.block_id,
                            confidence=inferred_conf,
                            payload={"signature": list(body_sig), "rows_preview": rows[:3]},
                            address=b.address,
                        )
                        resolved = agent_resolver(esc) if agent_resolver is not None else None
                        if resolved and isinstance(resolved.get("column_map"), dict):
                            header_map = {int(k): str(v) for k, v in resolved["column_map"].items()}
                            conf = float(resolved.get("confidence", 0.9))
                            col_defs, custom_keys = self._build_column_definitions(
                                b.table, header_map, {}, f"p{logical_page}:{b.block_id}"
                            )
                            active_header = (header_map, body_sig, custom_keys)
                            escalations.append(esc)
                        else:
                            escalations.append(esc)
                            gaps.append({
                                "reason": "unresolved_table_header",
                                "page": logical_page,
                                "block_id": b.block_id,
                                "confidence": round(inferred_conf, 4),
                                "address": b.address,
                            })
                            continue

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
                    extra_cols = {
                        ck: row[c]
                        for c, ck in custom_keys.items()
                        if c in row and row[c] != ""
                    }
                    label = mapped_vals.get("name", "")
                    total_raw = mapped_vals.get("total", "")
                    total_dec = parse_decimal_exact(total_raw)
                    if not label and total_dec is None and not mapped_vals.get("total_base") and not extra_cols:
                        continue

                    src_loc = f"page:{logical_page}:block:{b.block_id}:row:{r}"
                    active_sec_id = sec_stack[-1][0] if sec_stack else None
                    active_sec_title = sec_stack[-1][3] if sec_stack else None
                    active_heading_path = [entry[3] for entry in sec_stack]

                    # Returnable informational rows must never be added into items or total_amount.
                    if label and self._is_returnable_label(label):
                        node_id = f"tot_{len(current['totals']) + 1}"
                        current["totals"].append({
                            "node_id": node_id,
                            "parent_id": None,
                            "section_id": None,
                            "position": len(current["totals"]) + 1,
                            "label": label,
                            "kind": "returnable_informational",
                            "amount": str(total_dec) if total_dec is not None else None,
                            "rate": None,
                            "chapter_number": None,
                            "page": logical_page,
                            "source_location": src_loc,
                            "address": b.address,
                        })
                        continue

                    row_type = self._classify_row_type(label, mapped_vals, row_head)

                    if row_type in ("section_header", "subsection_header"):
                        sec_level = self._detect_section_level(label) or (
                            "subsection" if row_type == "subsection_header" else "section"
                        )
                        if sec_level == "chapter":
                            sec_stack.clear()
                            depth = 1
                        elif sec_level == "section":
                            while sec_stack and sec_stack[-1][1] != "chapter":
                                sec_stack.pop()
                            depth = len(sec_stack) + 1
                        else:
                            while sec_stack and sec_stack[-1][1] == "subsection":
                                sec_stack.pop()
                            depth = len(sec_stack) + 1
                        parent_sec_id = sec_stack[-1][0] if sec_stack else None
                        sec_pos = len(current["sections"]) + 1
                        sec_id = f"sec_{sec_pos}"
                        heading_path = [entry[3] for entry in sec_stack] + [label]
                        current["sections"].append({
                            "section_id": sec_id,
                            "parent_id": parent_sec_id,
                            "position": sec_pos,
                            "title": label,
                            "number": _extract_section_number(label),
                            "depth": depth,
                            "heading_path": heading_path,
                            "start_row": len(current["rows"]),
                            "end_row": None,
                            "declared_subtotal": None,
                            "computed_subtotal": None,
                            "address": b.address,
                        })
                        sec_stack.append((sec_id, sec_level, depth, label))
                        current["rows"].append({
                            "row_index": len(current["rows"]),
                            "row_type": row_type,
                            "section_id": sec_id,
                            "section_title": label,
                            "heading_path": heading_path,
                            "name": label,
                            "page": logical_page,
                            "row": r,
                            "source_location": src_loc,
                            "address": b.address,
                        })
                        continue

                    if row_type == "subtotal" and total_dec is not None:
                        low_lbl = _norm(label)
                        target_level: str | None = None
                        if "глав" in low_lbl:
                            target_level = "chapter"
                        elif "подраздел" in low_lbl:
                            target_level = "subsection"
                        elif "раздел" in low_lbl:
                            target_level = "section"
                        target_sec_id: str | None = active_sec_id
                        if target_level is not None:
                            for entry in reversed(sec_stack):
                                if entry[1] == target_level:
                                    target_sec_id = entry[0]
                                    break
                        if target_sec_id is not None:
                            for sec in reversed(current["sections"]):
                                if sec["section_id"] == target_sec_id:
                                    sec["declared_subtotal"] = str(total_dec)
                                    sec["end_row"] = len(current["rows"])
                                    break
                        current["rows"].append({
                            "row_index": len(current["rows"]),
                            "row_type": "subtotal",
                            "section_id": target_sec_id,
                            "section_title": active_sec_title,
                            "heading_path": active_heading_path,
                            "name": label,
                            "total_price_curr": total_raw,
                            "page": logical_page,
                            "row": r,
                            "source_location": src_loc,
                            "address": b.address,
                        })
                        continue

                    # Footer/total lines (arbitrary flexible kinds + hierarchical parent_id for "в т.ч.").
                    t_kind = self._classify_total_kind(label, total_head) if (label and total_dec is not None) else None
                    if row_type == "summary_row" or (
                        t_kind is not None
                        and not mapped_vals.get("qty")
                        and not mapped_vals.get("price")
                        and not mapped_vals.get("code")
                    ):
                        resolved_kind = t_kind or "grand_total"
                        node_id = f"tot_{len(current['totals']) + 1}"
                        vat_rate = self._extract_tax_rate(label, ()) if resolved_kind == "vat" else None
                        if vat_rate is not None and current["tax_rate"] is None:
                            current["tax_rate"] = vat_rate
                            current["passport"]["vat_rate"] = vat_rate
                        is_child = self._is_child_total_label(label)
                        parent_total_id = est_last_root_total[current_idx] if is_child else None
                        if not is_child:
                            est_last_root_total[current_idx] = node_id
                        current["totals"].append({
                            "node_id": node_id,
                            "parent_id": parent_total_id,
                            "section_id": None,
                            "position": len(current["totals"]) + 1,
                            "label": label,
                            "kind": resolved_kind,
                            "amount": str(total_dec) if total_dec is not None else None,
                            "rate": vat_rate,
                            "chapter_number": None,
                            "page": logical_page,
                            "source_location": src_loc,
                            "address": b.address,
                        })
                        if resolved_kind == "grand_total" and total_dec is not None:
                            current["total_amount"] = str(total_dec.quantize(Decimal("0.01")))
                        current["rows"].append({
                            "row_index": len(current["rows"]),
                            "row_type": "summary_row",
                            "section_id": None,
                            "section_title": None,
                            "heading_path": [],
                            "name": label,
                            "total_price_curr": total_raw,
                            "page": logical_page,
                            "row": r,
                            "source_location": src_loc,
                            "address": b.address,
                        })
                        continue

                    # Nested resource row attached to the preceding estimate item.
                    if self._is_resource_row(label, mapped_vals, has_parent_item=bool(current["items"])):
                        raw_unit = mapped_vals.get("unit")
                        u_base, u_mult, _ = normalize_unit(raw_unit, unit_aliases)
                        res_rec: dict[str, Any] = {
                            "resource_type": self._classify_resource_type(f"{mapped_vals.get('code', '')} {label}"),
                            "is_deductible": self._is_deductible_label(label, total_dec),
                            "code": mapped_vals.get("code"),
                            "name": label,
                            "unit": raw_unit,
                            "unit_base": u_base,
                            "unit_multiplier": str(u_mult),
                            "quantity": mapped_vals.get("qty"),
                            "price_base": mapped_vals.get("price_base"),
                            "price_curr": mapped_vals.get("price"),
                            "total_base": mapped_vals.get("total_base"),
                            "total_curr": mapped_vals.get("total"),
                            "index_code": mapped_vals.get("index_code"),
                            "index_value": mapped_vals.get("index_value"),
                            "transport_cost": None,
                            "zsr_cost": None,
                            "source_location": src_loc,
                        }
                        current["items"][-1].setdefault("resources", []).append(res_rec)
                        current["rows"].append({
                            "row_index": len(current["rows"]),
                            "row_type": "resource_row",
                            "section_id": active_sec_id,
                            "section_title": active_sec_title,
                            "heading_path": active_heading_path,
                            "code": mapped_vals.get("code"),
                            "name": label,
                            "unit": raw_unit,
                            "quantity": mapped_vals.get("qty"),
                            "unit_price_curr": mapped_vals.get("price"),
                            "total_price_curr": mapped_vals.get("total"),
                            "page": logical_page,
                            "row": r,
                            "source_location": src_loc,
                            "address": b.address,
                        })
                        continue

                    # Regular estimate item ("estimate as printed": never mutate printed numbers).
                    raw_unit = mapped_vals.get("unit")
                    unit_base, unit_mult, _ = normalize_unit(raw_unit, unit_aliases)
                    is_ded = self._is_deductible_label(label, total_dec)

                    item_attrs: dict[str, Any] = {}
                    cb_dict = {k: mapped_vals[k] for k in _COST_BREAKDOWN_ROLES if k in mapped_vals}
                    nr_sp_dict = {dst: mapped_vals[src] for src, dst in _NR_SP_ROLE_MAP.items() if src in mapped_vals}
                    ks3_dict = {dst: mapped_vals[src] for src, dst in _KS3_ROLE_MAP.items() if src in mapped_vals}
                    if cb_dict:
                        item_attrs["cost_breakdown"] = cb_dict
                    if nr_sp_dict:
                        item_attrs["nr_sp"] = nr_sp_dict
                    if ks3_dict:
                        item_attrs["ks3_amounts"] = ks3_dict
                    if mapped_vals.get("qty_per_unit"):
                        item_attrs["qty_per_unit"] = mapped_vals["qty_per_unit"]
                    if mapped_vals.get("qty_coeff"):
                        item_attrs["qty_coeff"] = mapped_vals["qty_coeff"]
                    if mapped_vals.get("cost_coeff"):
                        item_attrs["cost_coeff"] = mapped_vals["cost_coeff"]
                    if mapped_vals.get("labor_hours"):
                        item_attrs["labor_hours"] = mapped_vals["labor_hours"]
                    if mapped_vals.get("qty_formula"):
                        item_attrs["vor_formula"] = mapped_vals["qty_formula"]
                    if mapped_vals.get("vor_project_link"):
                        item_attrs["vor_project_link"] = mapped_vals["vor_project_link"]
                    if mapped_vals.get("estimate_pos"):
                        item_attrs["estimate_position_no"] = mapped_vals["estimate_pos"]

                    row_index = len(current["rows"])
                    item_record: dict[str, Any] = {
                        "row_index": row_index,
                        "row_type": "item",
                        "section_id": active_sec_id,
                        "section_title": active_sec_title,
                        "heading_path": active_heading_path,
                        "source_position_number": mapped_vals.get("pos"),
                        "code": mapped_vals.get("code"),
                        "name": label,
                        "unit": raw_unit,
                        "unit_base": unit_base,
                        "unit_multiplier": str(unit_mult),
                        "quantity": mapped_vals.get("qty"),
                        "unit_price_base": mapped_vals.get("price_base"),
                        "unit_price_curr": mapped_vals.get("price"),
                        "total_price_base": mapped_vals.get("total_base"),
                        "total_price_curr": mapped_vals.get("total"),
                        "index_code": mapped_vals.get("index_code"),
                        "index_value": mapped_vals.get("index_value"),
                        "work_type_name": mapped_vals.get("work_type_name"),
                        "is_deductible": is_ded,
                        "page": logical_page,
                        "row": r,
                        "source_location": src_loc,
                        "address": b.address,
                    }
                    if item_attrs:
                        item_record["attributes"] = item_attrs
                    if extra_cols:
                        item_record["extra_columns"] = extra_cols
                    if mapped_vals.get("work_type_name"):
                        wt_name = mapped_vals["work_type_name"]
                        if not any(w["title"] == wt_name for w in current["work_types"]):
                            current["work_types"].append({
                                "work_type_id": f"wt_{len(current['work_types']) + 1}",
                                "parent_id": None,
                                "position": len(current["work_types"]) + 1,
                                "title": wt_name,
                                "overhead_code": None,
                                "overhead_rate": None,
                                "overhead_rate_curr": None,
                                "profit_code": None,
                                "profit_rate": None,
                                "profit_rate_curr": None,
                            })
                    current["rows"].append(item_record)
                    current["items"].append(item_record)
                    current["rows_extracted"] = len(current["items"])

        # Run 4-level deterministic verifier per estimate (preserving printed values).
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
                    norm = _norm(str(token))
                    if norm and norm not in updated_roles[role]:
                        updated_roles[role].append(norm)
            for title in ex.get("title_tokens", ()):
                norm = _norm(str(title))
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
