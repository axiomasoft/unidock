"""Builder state and block/weight helper routines for `EstimateExtension`."""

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
)
from adapters.extensions.lexers import norm_text
from adapters.extensions.linear_head import LinearMultiClassHead
from adapters.extensions.module_base import TuneOptions

from extensions.estimates.engine.classify import (
    extract_tax_rate,
    is_title,
    update_passport_from_text,
)
from extensions.estimates.engine.records import new_estimate
from extensions.estimates.engine.rim import corroborated_service_blocks, printed_estimate
from extensions.estimates.engine.smeta_ru import extract_smeta_ru_structured
from extensions.estimates.parsers.dispatcher import default_raw_dispatcher
from extensions.estimates.training.classifiers import train_estimate_classifiers
from extensions.estimates.training.weights import (
    MANIFEST_FILE,
    load_classifier_weights,
    save_classifier_weights,
)
from extensions.estimates.verification import VerificationDiagnostic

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


def dispatch_raw_and_smeta(document: DomainDocument, state: EstimateBuilderState) -> Any:
    """Dispatch structured smeta-ru sheets and raw XML/native parsers before table fallback."""
    for block in document.blocks:
        printed = printed_estimate(block, state.weights, state.unit_aliases, len(state.estimates) + 1)
        if printed is not None:
            state.register_raw_estimate(printed)
            state.raw_consumed.add(block.block_id)
            state.accepted_block_ids.add(block.block_id)
            state.gaps.extend(printed["gaps"])
    backing = corroborated_service_blocks(document.blocks, state.estimates, state.weights)
    state.raw_consumed.update(backing)
    state.accepted_block_ids.update(backing)
    remaining = [b for b in document.blocks if b.block_id not in state.raw_consumed]
    smeta_res = extract_smeta_ru_structured(
        remaining, state.weights, state.unit_aliases, start_ordinal=len(state.estimates) + 1
    )
    for s_est in smeta_res.estimates:
        state.register_raw_estimate(s_est)
    state.accepted_block_ids.update(smeta_res.consumed_block_ids)
    state.gaps.extend(smeta_res.gaps)

    dispatcher = default_raw_dispatcher()
    for block in remaining:
        if block.block_id in smeta_res.consumed_block_ids:
            continue
        if (
            state.raw_dispatched > 0
            and state.estimates
            and block.metadata.get("format") == "gsfx"
            and block.block_id != "raw-input"
            and not block.metadata.get("raw_bytes")
        ):
            state.accepted_block_ids.add(block.block_id)
            continue
        dispatched = dispatcher.dispatch(
            block, state.weights, state.unit_aliases, start_ordinal=len(state.estimates) + 1
        )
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


def process_non_table_block(
    state: EstimateBuilderState,
    block: DomainBlock,
    logical_page: int,
    sheet_name: str | None,
) -> None:
    """Handle titles, unreadable markers, passport cues, and VAT markers outside tables."""
    if block.role in ("title", "header") and is_title(state.weights, block.text):
        state.accepted_block_ids.add(block.block_id)
        if block.address is None:
            state.gaps.append(
                {
                    "reason": "missing_address",
                    "page": logical_page,
                    "block_id": block.block_id,
                    "source_sheet_name": sheet_name,
                }
            )
        state.open_estimate(" ".join(block.text.split()), logical_page, block.address, 1.0, sheet_name=sheet_name)
        return
    if block.role == "unreadable":
        state.gap_block_ids.add(block.block_id)
        gap_rec = {
            "reason": "unreadable_block",
            "page": logical_page,
            "block_id": block.block_id,
            "source_sheet_name": sheet_name,
            "address": block.address,
        }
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


def fit_estimate_weights(
    model: DomainModelArtifact,
    examples: Sequence[Mapping[str, Any]],
    options: TuneOptions,
) -> Mapping[str, Any]:
    """Update token lexicons and classifier weights from gold-verified examples."""
    updated_roles: dict[str, list[str]] = {
        role: list(vals) for role, vals in model.weights["column_role_tokens"].items()
    }
    updated_titles = list(model.weights["title_tokens"])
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

    base_cw = model.weights.get("classifier_weights")
    if model.weights_dir and (Path(model.weights_dir) / MANIFEST_FILE).is_file():
        base_cw = load_classifier_weights(model.weights_dir)
    updated_classifiers = train_estimate_classifiers(base_cw, examples)
    stored_cw = updated_classifiers
    if options.weights_dir is not None:
        save_classifier_weights(options.weights_dir, updated_classifiers)
        stored_cw = {
            name: {"classes": list(head["classes"]), "bias": {}, "tokens": {}, "features": {}}
            for name, head in updated_classifiers.items()
        }
    return {
        **model.weights,
        "column_role_tokens": updated_roles,
        "title_tokens": updated_titles,
        "classifier_weights": stored_cw,
    }
