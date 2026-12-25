"""Detachable Estimate D12 extension operating strictly over DB observations.

Zero hardcoded domain regexes: all lexicons, thresholds, and weights live in external
versioned `model.json` (plus optional per-module trainable `weights_dir`).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal, ROUND_HALF_UP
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

_DEFAULT_MODEL_PATH = Path(__file__).with_name("model.json")


def _norm(text: str) -> str:
    return " ".join((text or "").split()).casefold().replace("ё", "е")


class EstimateExtension(DomainModule):
    """Estimate extraction engine driven by external `model.json` + structural/Decimal analysis."""

    def __init__(self, model: DomainModelArtifact | None = None, *, model_path: Path | str | None = None) -> None:
        self.descriptor = DomainModuleDescriptor(
            family="estimates_domain",
            version="1",
            rules_version="estimates-d12/1",
            result_schema="estimate-analysis/1",
            narrowing_only=True,
        )
        if model is not None:
            self.model = model
        else:
            self.model = DomainModelArtifact.from_json_file(model_path or _DEFAULT_MODEL_PATH)

    def _map_header_row(self, rows: Sequence[tuple[int, Mapping[int, str]]]) -> tuple[dict[int, str], int | None, float]:
        role_tokens: Mapping[str, Sequence[str]] = self.model.weights["column_role_tokens"]
        best: tuple[dict[int, str], int | None, float] = ({}, None, 0.0)
        for r, row in rows:
            mapped: dict[int, str] = {}
            for col, text in row.items():
                low = _norm(text)
                for role, tokens in role_tokens.items():
                    if role in mapped.values():
                        continue
                    if any(_norm(tok) in low for tok in tokens):
                        mapped[col] = role
                        break
            if len(mapped) >= 3 and "name" in mapped.values() and "total" in mapped.values():
                conf = min(1.0, len(mapped) / max(len(role_tokens), 1))
                if conf > best[2]:
                    best = (mapped, r, conf)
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

    def _is_title(self, text: str) -> bool:
        low = _norm(text)
        return any(_norm(tok) in low for tok in self.model.weights["title_tokens"])

    def _is_summary_row(self, name_text: str) -> bool:
        low = _norm(name_text)
        return any(low.startswith(_norm(tok)) for tok in self.model.weights["summary_row_tokens"])

    def _extract_tax_rate(self, block_text: str, numbers: Sequence[Any]) -> str | None:
        low = _norm(block_text)
        if not any(_norm(tok) in low for tok in self.model.weights["tax_tokens"]):
            return None
        for obs in numbers:
            if obs.unit and "%" in obs.unit:
                return str(obs.value)
        for token in block_text.replace("%", " % ").split():
            val = parse_decimal_exact(token)
            if val is not None and Decimal("0") <= val <= Decimal("100"):
                return str(val)
        return None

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

        estimates: list[dict[str, Any]] = []
        conflicts: list[dict[str, Any]] = []
        gaps: list[dict[str, Any]] = []
        escalations: list[DomainEscalationRequest] = []

        current: dict[str, Any] | None = None
        # Memory of active column mapping + structural type signature for detached headers.
        active_header: tuple[dict[int, str], tuple[str, ...]] | None = None

        def open_estimate(title: str, page: int, address: dict[str, Any] | None, conf: float) -> dict[str, Any]:
            nonlocal current, active_header
            est = {
                "estimate_id": f"est_{len(estimates) + 1}",
                "title": title,
                "start_page": page,
                "pages": [page],
                "source_address": address,
                "confidence": round(conf, 4),
                "items": [],
                "grand_total": None,
                "tax_rate": None,
                "detached_headers_linked": 0,
            }
            estimates.append(est)
            current = est
            active_header = None
            return est

        for logical_page, _phys_page, page_blocks in ordered_pages:
            if current is not None and logical_page not in current["pages"]:
                current["pages"].append(logical_page)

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
                        tax = self._extract_tax_rate(b.text, b.numbers)
                        if tax is not None:
                            current["tax_rate"] = tax
                    continue

                rows = table_rows(b.table)
                header_map, header_row, conf = self._map_header_row(rows)
                body_sig = column_type_signature(b.table, skip_rows=(header_row,) if header_row is not None else ())
                linked_detached = False

                if header_map:
                    active_header = (header_map, body_sig)
                elif active_header is not None and signature_similarity(active_header[1], body_sig) >= sig_threshold:
                    header_map = active_header[0]
                    conf = signature_similarity(active_header[1], body_sig)
                    linked_detached = True
                else:
                    # Try domain-neutral structural + Decimal arithmetic triple discovery.
                    inferred, inferred_conf = self._map_by_structure_and_math(rows, body_sig, tolerance)
                    if inferred and inferred_conf >= conf_threshold:
                        header_map = inferred
                        conf = inferred_conf
                        active_header = (header_map, body_sig)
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
                            active_header = (header_map, body_sig)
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
                if linked_detached:
                    current["detached_headers_linked"] += 1

                for r, row in rows:
                    if header_row is not None and r <= header_row:
                        continue
                    mapped_vals = {role: row[c] for c, role in header_map.items() if c in row}
                    label = mapped_vals.get("name", "")
                    total_dec = parse_decimal_exact(mapped_vals.get("total", ""))
                    if label and self._is_summary_row(label) and total_dec is not None:
                        current["grand_total"] = str(total_dec.quantize(Decimal("0.01")))
                        continue
                    if not label and total_dec is None:
                        continue
                    current["items"].append({"page": logical_page, "row": r, **mapped_vals, "address": b.address})

                    qty_dec = parse_decimal_exact(mapped_vals.get("qty", ""))
                    price_dec = parse_decimal_exact(mapped_vals.get("price", ""))
                    if qty_dec is not None and price_dec is not None and total_dec is not None:
                        expected = (qty_dec * price_dec).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                        actual = total_dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                        if abs(expected - actual) > tolerance:
                            conflicts.append({
                                "kind": "row_product_mismatch",
                                "estimate_id": current["estimate_id"],
                                "page": logical_page,
                                "row": r,
                                "expected": str(expected),
                                "actual": str(actual),
                                "address": b.address,
                            })

        for est in estimates:
            totals = [parse_decimal_exact(it.get("total", "")) for it in est["items"]]
            valid_totals = [v for v in totals if v is not None]
            if est["grand_total"] is not None and valid_totals:
                sum_val = sum(valid_totals, Decimal(0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                gt_val = Decimal(est["grand_total"]).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                if abs(sum_val - gt_val) > tolerance:
                    conflicts.append({
                        "kind": "grand_total_mismatch",
                        "estimate_id": est["estimate_id"],
                        "expected_sum": str(sum_val),
                        "declared_total": str(gt_val),
                    })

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
                "detached_headers_linked": sum(e["detached_headers_linked"] for e in estimates),
                "escalations": len(escalations),
            },
        )

    def tune(self, examples: Sequence[Mapping[str, Any]], *, new_version: str) -> DomainModelArtifact:
        """Updates external `model.json` feature tokens strictly from allowed D15 cohorts."""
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
        new_weights = {
            **self.model.weights,
            "column_role_tokens": updated_roles,
            "title_tokens": updated_titles,
        }
        self.model = DomainModelArtifact.create(
            self.descriptor.family,
            new_version,
            new_weights,
            weights_dir=self.model.weights_dir,
        )
        return self.model
