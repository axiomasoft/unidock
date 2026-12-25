"""Detachable Technical Specification (TZ) D12 extension over DB observations.

Zero hardcoded domain regexes: consumes normalized `NumericObservation`s from
`fs.srch_observation_number` plus external versioned `model.json` dictionaries and
optional per-module trainable `weights_dir`.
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
from adapters.extensions.structural import table_rows

from extensions.tz.engine.parameters import (
    extract_from_numbers,
    extract_token_attributes,
    merge_params,
    norm_text,
    norm_unit,
)

_DEFAULT_MODEL_PATH = Path(__file__).resolve().parents[1] / "model.json"


class TechnicalSpecExtension(DomainModule):
    """Extracts equipment and normalized parameters driven by external `model.json`."""

    def __init__(self, model: DomainModelArtifact | None = None, *, model_path: Path | str | None = None) -> None:
        self.descriptor = DomainModuleDescriptor(
            family="tz_domain",
            version="1",
            rules_version="tz_d12_v1",
            result_schema="tz_equipment_table_v1",
            narrowing_only=True,
        )
        if model is not None:
            self.model = model
        else:
            self.model = DomainModelArtifact.from_json_file(model_path or _DEFAULT_MODEL_PATH)

    def _has_equipment_token(self, text: str) -> bool:
        low = norm_text(text)
        return any(norm_text(kw) in low for kw in self.model.weights["equipment_tokens"])

    def _is_header_row(self, text: str) -> bool:
        low = norm_text(text)
        return any(norm_text(tok) in low for tok in self.model.weights["header_tokens"])

    def _record_equipment(
        self,
        items: list[dict[str, Any]],
        conflicts: list[dict[str, Any]],
        name: str,
        params: dict[str, list[str]],
        page: int,
        address: dict[str, Any] | None,
    ) -> None:
        clean_name = " ".join(name.split())
        if not clean_name:
            return
        conf = 0.9 if params else 0.55
        items.append({
            "name": clean_name,
            "page": page,
            "confidence": conf,
            "parameters": {k: v[0] for k, v in params.items()},
            "all_values": params,
            "source_address": address,
        })
        for k, vals in params.items():
            if len(vals) > 1:
                conflicts.append({
                    "kind": "ambiguous_parameter",
                    "equipment": clean_name,
                    "parameter": k,
                    "values": vals,
                    "page": page,
                    "address": address,
                })

    def analyze(
        self,
        document: DomainDocument,
        *,
        agent_resolver: AgentResolver | None = None,
    ) -> DomainAnalysisResult:
        equipment_rows: list[dict[str, Any]] = []
        conflicts: list[dict[str, Any]] = []
        gaps: list[dict[str, Any]] = []
        escalations: list[DomainEscalationRequest] = []
        threshold = float(self.model.weights.get("confidence_threshold", 0.5))
        unit_map: Mapping[str, str] = self.model.weights["unit_to_parameter"]

        for b in document.blocks:
            if b.visibility in ("hidden", "ocg_off"):
                continue
            if b.role == "unreadable":
                gaps.append({
                    "reason": "unreadable_block",
                    "page": b.page,
                    "block_id": b.block_id,
                    "address": b.address,
                })
                continue
            if b.address is None:
                gaps.append({
                    "reason": "missing_address",
                    "page": b.page,
                    "block_id": b.block_id,
                })

            if b.table:
                for _r, row in table_rows(b.table):
                    row_vals = [row[c] for c in sorted(row) if row[c]]
                    if not row_vals:
                        continue
                    joined = " ; ".join(row_vals)
                    row_attrs = extract_token_attributes(self.model.weights, joined)
                    has_eq = self._has_equipment_token(joined)
                    if not row_attrs and not has_eq and self._is_header_row(joined):
                        continue
                    if has_eq or row_attrs:
                        self._record_equipment(
                            equipment_rows,
                            conflicts,
                            row_vals[0],
                            row_attrs,
                            b.page,
                            b.address,
                        )
                if b.numbers and equipment_rows and equipment_rows[-1]["page"] == b.page:
                    # Attach structured DB numeric observations belonging to the table block.
                    num_params = extract_from_numbers(unit_map, b.numbers)
                    last = equipment_rows[-1]
                    for k, vals in num_params.items():
                        existing = last["all_values"].setdefault(k, [])
                        for v in vals:
                            if v not in existing:
                                existing.append(v)
                        last["parameters"][k] = existing[0]
                        last["confidence"] = 0.9
                continue

            params = merge_params(self.model.weights, b.numbers, b.text)
            has_eq = self._has_equipment_token(b.text)
            if not has_eq and not params:
                continue
            name = b.text.split(",")[0].split(".")[0][:80].strip()
            if has_eq and not params and threshold > 0.5:
                esc = DomainEscalationRequest(
                    target_id=f"tz:{b.page}:{b.block_id}",
                    reason="equipment_without_structured_params",
                    page=b.page,
                    block_id=b.block_id,
                    confidence=0.4,
                    payload={"text": b.text},
                    address=b.address,
                )
                escalations.append(esc)
                resolved = agent_resolver(esc) if agent_resolver is not None else None
                if resolved and isinstance(resolved.get("parameters"), dict):
                    params = {str(k): [str(v)] for k, v in resolved["parameters"].items()}
            self._record_equipment(equipment_rows, conflicts, name, params, b.page, b.address)

        return DomainAnalysisResult(
            module=self.descriptor,
            model_sha=self.model.sha256,
            doc_id=document.doc_id,
            entities=tuple(equipment_rows),
            conflicts=tuple(conflicts),
            gaps=tuple(gaps),
            escalations=tuple(escalations),
            stats={
                "equipment_count": len(equipment_rows),
                "parameters_extracted": sum(len(e["parameters"]) for e in equipment_rows),
                "conflicts": len(conflicts),
                "escalations": len(escalations),
            },
        )

    def tune(self, examples: Sequence[Mapping[str, Any]], *, new_version: str) -> DomainModelArtifact:
        """Updates external `model.json` tokens and unit mappings from allowed D15 cohorts."""
        guard_domain_training_cohort(examples)
        equipment_tokens = list(self.model.weights["equipment_tokens"])
        unit_map = dict(self.model.weights["unit_to_parameter"])
        for ex in examples:
            for tok in ex.get("equipment_tokens", ()):
                norm = norm_text(str(tok))
                if norm and norm not in equipment_tokens:
                    equipment_tokens.append(norm)
            for unit, param in ex.get("unit_to_parameter", {}).items():
                key = norm_unit(str(unit))
                if key:
                    unit_map[key] = str(param)
        new_weights = with_training_lineage(
            {
                **self.model.weights,
                "equipment_tokens": equipment_tokens,
                "unit_to_parameter": unit_map,
            },
            examples,
        )
        self.model = DomainModelArtifact.create(
            self.descriptor.family,
            new_version,
            new_weights,
            weights_dir=self.model.weights_dir,
        )
        return self.model
