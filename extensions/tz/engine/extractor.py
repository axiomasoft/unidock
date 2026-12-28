"""Detachable Technical Specification (TZ) D12 extension over DB observations.

Zero hardcoded domain regexes: consumes normalized `NumericObservation`s from
`fs.srch_observation_number` plus external versioned `model.json` dictionaries and
optional per-module trainable `weights_dir`.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.extensions.base import (
    DomainBlock,
    DomainDocument,
    DomainEscalationRequest,
    DomainModelArtifact,
    DomainModuleDescriptor,
)
from adapters.extensions.grounding import GroundedVerifier
from adapters.extensions.lexers import AhoCorasickMatcher, UnicodeTableDfa, norm_text
from adapters.extensions.module_base import BaseDomainModule, TuneOptions, WorkContext
from adapters.extensions.structural import table_rows

from extensions.tz.engine.gliner_grounded import Gliner2Extractor, classify_gost_stamp
from extensions.tz.engine.parameters import (
    extract_from_numbers,
    extract_token_attributes,
    merge_params,
    norm_unit,
)

_EXT_ROOT = Path(__file__).resolve().parents[1]
_DEFAULT_LEXICON_PATH = _EXT_ROOT / "lexicon.json"
_DEFAULT_FSM_PATH = _EXT_ROOT / "lexer_fsm.json"

_TZ_DESCRIPTOR = DomainModuleDescriptor(
    family="tz_domain",
    version="1",
    rules_version="tz_d12_v1",
    result_schema="tz_equipment_table_v1",
    narrowing_only=True,
)


class TechnicalSpecExtension(BaseDomainModule):
    """Extracts equipment and normalized parameters driven by external `model.json`."""

    def __init__(
        self,
        model: DomainModelArtifact | None = None,
        *,
        model_path: Path | str | None = None,
        use_gliner: bool = False,
        gliner_model_path: str | None = None,
    ) -> None:
        super().__init__(
            _TZ_DESCRIPTOR,
            model=model,
            model_path=model_path,
            package_dir=_EXT_ROOT,
        )
        self.lexicon: dict[str, Any] = json.loads(_DEFAULT_LEXICON_PATH.read_text(encoding="utf-8"))
        self.dfa = UnicodeTableDfa.from_json_file(_DEFAULT_FSM_PATH)
        self._use_gliner = bool(use_gliner or gliner_model_path)
        self._gliner = Gliner2Extractor(self.lexicon, self.dfa, model_path=gliner_model_path)
        self._rebuild_matchers()

    def _rebuild_matchers(self) -> None:
        eq_vocab = list(self.model.weights.get("equipment_tokens") or ())
        for tok in self.lexicon.get("equipment_tokens") or ():
            if tok not in eq_vocab:
                eq_vocab.append(tok)
        self._eq_matcher = AhoCorasickMatcher(eq_vocab)
        self._hdr_matcher = AhoCorasickMatcher(self.model.weights.get("header_tokens") or ())

    def _on_model_updated(self) -> None:
        self._rebuild_matchers()

    def _has_equipment_token(self, text: str) -> bool:
        return bool(self._eq_matcher.find_all(norm_text(text)))

    def _is_header_row(self, text: str) -> bool:
        return bool(self._hdr_matcher.find_all(norm_text(text)))

    def _record_equipment(
        self,
        work: WorkContext,
        name: str,
        params: dict[str, list[str]],
        page: int,
        address: dict[str, Any] | None,
    ) -> None:
        clean_name = " ".join(name.split())
        if not clean_name:
            return
        conf = 0.9 if params else 0.55
        work.entities.append(
            {
                "name": clean_name,
                "page": page,
                "confidence": conf,
                "parameters": {k: v[0] for k, v in params.items()},
                "all_values": params,
                "source_address": address,
            }
        )
        for key, vals in params.items():
            if len(vals) > 1:
                work.conflicts.append(
                    {
                        "kind": "ambiguous_parameter",
                        "equipment": clean_name,
                        "parameter": key,
                        "values": vals,
                        "page": page,
                        "address": address,
                    }
                )

    def _attach_block_numbers(
        self,
        work: WorkContext,
        block: DomainBlock,
        unit_map: Mapping[str, str],
    ) -> None:
        if not block.numbers or not work.entities or work.entities[-1]["page"] != block.page:
            return
        num_params = extract_from_numbers(unit_map, block.numbers)
        last = work.entities[-1]
        for key, vals in num_params.items():
            existing = last["all_values"].setdefault(key, [])
            for val in vals:
                if val not in existing:
                    existing.append(val)
            last["parameters"][key] = existing[0]
            last["confidence"] = 0.9

    def _process_table_block(
        self,
        block: DomainBlock,
        bkey: str,
        work: WorkContext,
        unit_map: Mapping[str, str],
        stamp_blocks: set[str],
    ) -> None:
        if block.table is None:
            raise RuntimeError("expected_table_block")
        before_cnt = len(work.entities)
        for _r, row in table_rows(block.table):
            row_vals = [row[c] for c in sorted(row) if row[c]]
            if not row_vals:
                continue
            joined = " ; ".join(row_vals)
            row_attrs = extract_token_attributes(self.model.weights, joined)
            has_eq = self._has_equipment_token(joined)
            if not row_attrs and not has_eq and self._is_header_row(joined):
                continue
            if has_eq or row_attrs:
                self._record_equipment(work, row_vals[0], row_attrs, block.page, block.address)
        self._attach_block_numbers(work, block, unit_map)
        if len(work.entities) > before_cnt:
            ent_id = f"tz:{block.block_id}:{len(work.entities)}"
            work.accept_block(bkey, entity_id=ent_id, kind="equipment", address=block.address)
        elif block.block_id in stamp_blocks:
            work.accept_block(bkey)
        else:
            work.ignore_block(bkey, "non_equipment_table")

    def _enrich_with_gliner(
        self,
        text: str,
        params: dict[str, list[str]],
        has_eq: bool,
    ) -> tuple[bool, bool]:
        if not self._use_gliner:
            return has_eq, False
        label_groups = self.lexicon.get("gliner_label_groups") or (("equipment", "protection_rating"),)
        spans = self._gliner.extract(text, label_groups)
        for span in spans:
            if span.label == "equipment":
                has_eq = True
            elif span.label == "protection_rating":
                ratings = params.setdefault("rating", [])
                val = span.text.upper()
                if val not in ratings:
                    ratings.append(val)
        return has_eq, True

    def _resolve_missing_params(
        self,
        block: DomainBlock,
        work: WorkContext,
        block_texts: Mapping[str, str],
    ) -> tuple[dict[str, list[str]], int]:
        esc = DomainEscalationRequest(
            target_id=f"tz:{block.page}:{block.block_id}",
            reason="equipment_without_structured_params",
            page=block.page,
            block_id=block.block_id,
            confidence=0.4,
            payload={"text": block.text},
            address=block.address,
        )
        work.escalations.append(esc)
        resolver = work.ctx.agent_resolver
        resolved = resolver(esc) if resolver is not None else None
        if not (resolved and isinstance(resolved.get("parameters"), dict)):
            return {}, 0
        ver = GroundedVerifier.verify_quote(resolved, block_texts)
        if ver["ok"]:
            return {str(k): [str(v)] for k, v in resolved["parameters"].items()}, 0
        work.gaps.append(
            {
                "reason": "ungrounded_llm_reject",
                "page": block.page,
                "block_id": block.block_id,
                "address": block.address,
            }
        )
        return {}, 1

    def _process_text_block(
        self,
        block: DomainBlock,
        bkey: str,
        work: WorkContext,
        block_texts: Mapping[str, str],
        stamp_blocks: set[str],
        threshold: float,
    ) -> tuple[int, bool]:
        params = merge_params(self.model.weights, block.numbers, block.text)
        has_eq = self._has_equipment_token(block.text)
        has_eq, gliner_used = self._enrich_with_gliner(block.text, params, has_eq)
        if not has_eq and not params:
            if block.block_id in stamp_blocks:
                work.accept_block(bkey)
            else:
                work.ignore_block(bkey, "non_equipment_text")
            return 0, gliner_used
        name = block.text.split(",")[0].split(".")[0][:80].strip()
        rejects = 0
        if has_eq and not params and threshold >= 0.5:
            params, rejects = self._resolve_missing_params(block, work, block_texts)
        self._record_equipment(work, name, params, block.page, block.address)
        ent_id = f"tz:{block.block_id}:{len(work.entities)}"
        work.accept_block(bkey, entity_id=ent_id, kind="equipment", address=block.address)
        return rejects, gliner_used

    def extract(self, document: DomainDocument, work: WorkContext) -> None:
        threshold = float(self.model.weights.get("confidence_threshold", 0.5))
        unit_map: Mapping[str, str] = self.model.weights["unit_to_parameter"]
        block_texts = {b.block_id: b.text for b in document.blocks}
        gost_stamps = classify_gost_stamp(document.blocks, self.lexicon)
        stamp_blocks = {s["block_id"] for s in gost_stamps}
        ungrounded_rejects = 0
        gliner_invoked = False

        for block, bkey in work.iter_visible_blocks(record_missing_address=True):
            if block.table:
                self._process_table_block(block, bkey, work, unit_map, stamp_blocks)
            else:
                rejects, used = self._process_text_block(block, bkey, work, block_texts, stamp_blocks, threshold)
                ungrounded_rejects += rejects
                gliner_invoked = gliner_invoked or used

        work.stats.update(
            {
                "equipment_count": len(work.entities),
                "parameters_extracted": sum(len(e["parameters"]) for e in work.entities),
                "conflicts": len(work.conflicts),
                "escalations": len(work.escalations),
                "gost_stamps": gost_stamps,
                "ungrounded_llm_rejects": ungrounded_rejects,
                "aho_backend": self._eq_matcher.backend,
                "gliner_invoked": gliner_invoked,
                "gliner_backend": self._gliner.backend if gliner_invoked else "lexicon_dfa_only",
            }
        )

    def _fit_weights(
        self,
        examples: Sequence[Mapping[str, Any]],
        options: TuneOptions,
    ) -> Mapping[str, Any]:
        _ = options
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
        return {
            **self.model.weights,
            "equipment_tokens": equipment_tokens,
            "unit_to_parameter": unit_map,
        }
