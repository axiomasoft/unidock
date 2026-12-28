"""Template-method base class and execution/tuning contexts for D12/v2 domain modules."""

from __future__ import annotations

import json
from abc import abstractmethod
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from adapters.extensions.base import (
    AgentResolver,
    DomainAnalysisResult,
    DomainBlock,
    DomainDocument,
    DomainEscalationRequest,
    DomainModelArtifact,
    DomainModule,
    DomainModuleDescriptor,
    guard_domain_training_cohort,
    with_training_lineage,
)
from adapters.extensions.coverage import CoverageAccountant
from adapters.extensions.provenance import ProvDagBuilder
from adapters.extensions.weights_store import (
    DEFAULT_MANIFEST_FILE,
    DEFAULT_WEIGHTS_FILE,
    DEFAULT_WEIGHTS_SCHEMA,
    load_weights,
    save_weights,
)

_ANALYZE_COMPAT_KEYS = frozenset(
    {
        "agent_resolver",
        "revoked_revs",
        "gate_epoch",
        "expected_epoch",
        "validate_outputs",
    }
)
_TUNE_COMPAT_KEYS = frozenset({"weights_dir", "reserved_families"})


@dataclass(frozen=True)
class ExecutionContext:
    """Typed execution options forwarded uniformly from `DomainOrchestrator` to modules."""

    revoked_revs: tuple[str, ...] = ()
    gate_epoch: int = 0
    expected_epoch: int | None = None
    agent_resolver: AgentResolver | None = None
    validate_outputs: bool = False

    def __post_init__(self) -> None:
        normalized = tuple(sorted({str(r) for r in self.revoked_revs if r}))
        object.__setattr__(self, "revoked_revs", normalized)


@dataclass(frozen=True)
class TuneOptions:
    """Typed tuning options forwarded uniformly across `DomainOrchestrator.tune()`."""

    weights_dir: Path | str | None = None
    reserved_families: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        normalized = tuple(sorted({str(f) for f in self.reserved_families if f}))
        object.__setattr__(self, "reserved_families", normalized)


def _resolve_execution_context(
    ctx: ExecutionContext | None,
    compat_kwargs: Mapping[str, Any],
) -> ExecutionContext:
    unknown = sorted(set(compat_kwargs) - _ANALYZE_COMPAT_KEYS)
    if unknown:
        raise TypeError(f"unexpected analyze keyword argument(s): {', '.join(unknown)}")
    base = ctx or ExecutionContext()
    if not compat_kwargs:
        return base
    return ExecutionContext(
        revoked_revs=compat_kwargs.get("revoked_revs", base.revoked_revs),
        gate_epoch=int(compat_kwargs.get("gate_epoch", base.gate_epoch)),
        expected_epoch=compat_kwargs.get("expected_epoch", base.expected_epoch),
        agent_resolver=compat_kwargs.get("agent_resolver", base.agent_resolver),
        validate_outputs=bool(compat_kwargs.get("validate_outputs", base.validate_outputs)),
    )


def _resolve_tune_options(
    options: TuneOptions | None,
    compat_kwargs: Mapping[str, Any],
) -> TuneOptions:
    unknown = sorted(set(compat_kwargs) - _TUNE_COMPAT_KEYS)
    if unknown:
        raise TypeError(f"unexpected tune keyword argument(s): {', '.join(unknown)}")
    base = options or TuneOptions()
    if not compat_kwargs:
        return base
    return TuneOptions(
        weights_dir=compat_kwargs.get("weights_dir", base.weights_dir),
        reserved_families=compat_kwargs.get("reserved_families", base.reserved_families),
    )


@dataclass
class WorkContext:
    """Mutable per-document workspace managed by `BaseDomainModule.analyze()`."""

    document: DomainDocument
    ctx: ExecutionContext
    accountant: CoverageAccountant
    dag: ProvDagBuilder
    source_keys: tuple[str, ...]
    entities: list[dict[str, Any]] = field(default_factory=list)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    gaps: list[dict[str, Any]] = field(default_factory=list)
    escalations: list[DomainEscalationRequest] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)
    schema_cache_hits: int = 0

    def iter_visible_blocks(
        self,
        *,
        record_missing_address: bool = False,
        preserve_hidden: Callable[[DomainBlock], bool] | None = None,
    ) -> Iterator[tuple[DomainBlock, str]]:
        """Yields processable `(block, bkey)` pairs while accounting hidden & unreadable blocks."""
        for block, bkey in zip(self.document.blocks, self.source_keys, strict=False):
            if block.visibility in ("hidden", "ocg_off") and not (preserve_hidden and preserve_hidden(block)):
                if not self.accountant.has_seen(bkey):
                    self.accountant.ignore(bkey, "hidden_layer")
                continue
            if block.role == "unreadable":
                if not self.accountant.has_seen(bkey):
                    self.accountant.gap(bkey)
                self.gaps.append(
                    {
                        "reason": "unreadable_block",
                        "page": block.page,
                        "block_id": block.block_id,
                        "address": block.address,
                    }
                )
                continue
            if record_missing_address and block.address is None:
                self.gaps.append(
                    {
                        "reason": "missing_address",
                        "page": block.page,
                        "block_id": block.block_id,
                    }
                )
            yield block, bkey

    def accept_block(
        self,
        bkey: str,
        entity: dict[str, Any] | None = None,
        *,
        entity_id: str | None = None,
        kind: str = "entity",
        role: str = "primary_value",
        address: Mapping[str, Any] | None = None,
        source_rev: str | None = None,
    ) -> None:
        """Marks `bkey` accepted, optionally appends `entity`, and records PROV-DM derivation."""
        if not self.accountant.has_seen(bkey):
            self.accountant.accept(bkey)
        if entity is not None:
            self.entities.append(entity)
        if entity_id is not None:
            rev = source_rev if source_rev is not None else self.document.source_sha
            self.dag.add_entity(entity_id, kind=kind, source_rev=rev, address=address)
            self.dag.add_derivation(bkey, entity_id, role, address or {}, source_rev=rev)

    def ignore_block(self, bkey: str, reason: str = "non_content") -> None:
        if not self.accountant.has_seen(bkey):
            self.accountant.ignore(bkey, reason)

    def gap_block(self, bkey: str, gap_record: dict[str, Any] | None = None) -> None:
        if not self.accountant.has_seen(bkey):
            self.accountant.gap(bkey)
        if gap_record is not None:
            self.gaps.append(gap_record)


class BaseDomainModule(DomainModule):
    """Template-method base class eliminating boilerplate across D12/v2 extensions.

    Automatically handles `model.json`/`schema.json` loading, external weights verification,
    transitive revocation & `gate_epoch` invalidation, Coverage Accounting `A ⊔ I ⊔ G = S`,
    PROV-DM DAG finalization, optional `schema.json` output validation, and D15 cohort tuning.
    """

    def __init__(
        self,
        descriptor: DomainModuleDescriptor,
        *,
        model: DomainModelArtifact | None = None,
        model_path: Path | str | None = None,
        schema_path: Path | str | None = None,
        package_dir: Path | str | None = None,
        default_weights: Mapping[str, Any] | None = None,
        schema: Mapping[str, Any] | None = None,
    ) -> None:
        self.descriptor = descriptor
        self.package_dir = Path(package_dir) if package_dir is not None else None
        self.model = self._load_initial_model(model, model_path, default_weights)
        self._schema: dict[str, Any] | None = self._load_initial_schema(schema, schema_path)
        self._validator: Any | None = None

    def _load_initial_model(
        self,
        model: DomainModelArtifact | None,
        model_path: Path | str | None,
        default_weights: Mapping[str, Any] | None,
    ) -> DomainModelArtifact:
        if model is not None:
            return model
        resolved = (
            Path(model_path)
            if model_path is not None
            else ((self.package_dir / "model.json") if self.package_dir is not None else None)
        )
        if resolved is not None and resolved.is_file():
            return DomainModelArtifact.from_json_file(resolved)
        if default_weights is not None:
            return DomainModelArtifact.create(self.descriptor.family, self.descriptor.version, default_weights)
        raise FileNotFoundError(f"missing model.json for domain module {self.descriptor.family}")

    def _load_initial_schema(
        self,
        schema: Mapping[str, Any] | None,
        schema_path: Path | str | None,
    ) -> dict[str, Any] | None:
        if schema is not None:
            return dict(schema)
        resolved = (
            Path(schema_path)
            if schema_path is not None
            else ((self.package_dir / "schema.json") if self.package_dir is not None else None)
        )
        if resolved is not None and resolved.is_file():
            return json.loads(resolved.read_text(encoding="utf-8"))
        return None

    @property
    def output_schema(self) -> dict[str, Any] | None:
        return dict(self._schema) if self._schema is not None else None

    def validate_entity(self, entity: Mapping[str, Any]) -> None:
        """Validates one emitted entity against the module's `schema.json`."""
        if self._schema is None:
            raise ValueError(f"missing_output_schema:{self.descriptor.family}")
        if self._validator is None:
            import jsonschema

            self._validator = jsonschema.Draft202012Validator(self._schema)
        self._validator.validate(dict(entity))

    def load_external_weights(
        self,
        *,
        weights_file: str = DEFAULT_WEIGHTS_FILE,
        manifest_file: str = DEFAULT_MANIFEST_FILE,
        expected_schema: str | None = None,
        use_cache: bool = True,
    ) -> dict[str, Any] | None:
        """Loads and verifies external weights from `self.model.weights_dir` when present."""
        if not self.model.weights_dir:
            return None
        folder = Path(self.model.weights_dir)
        if not (folder / manifest_file).is_file():
            return None
        return load_weights(
            folder,
            weights_file=weights_file,
            manifest_file=manifest_file,
            expected_schema=expected_schema,
            expected_family=self.descriptor.family,
            use_cache=use_cache,
        )

    def save_external_weights(
        self,
        payload: Mapping[str, Any],
        *,
        weights_dir: Path | str,
        weights_file: str = DEFAULT_WEIGHTS_FILE,
        manifest_file: str = DEFAULT_MANIFEST_FILE,
        schema: str = DEFAULT_WEIGHTS_SCHEMA,
    ) -> dict[str, Any]:
        return save_weights(
            weights_dir,
            payload,
            module_family=self.descriptor.family,
            weights_file=weights_file,
            manifest_file=manifest_file,
            schema=schema,
        )

    def _block_key(self, block: DomainBlock) -> str:
        return f"p{block.page}:{block.block_id}"

    def _collect_document_revs(self, document: DomainDocument) -> set[str]:
        revs: set[str] = set()
        if document.source_sha:
            revs.add(str(document.source_sha))
        for block in document.blocks:
            if block.visibility in ("hidden", "ocg_off"):
                continue
            if isinstance(block.metadata, Mapping) and block.metadata.get("source_rev"):
                revs.add(str(block.metadata["source_rev"]))
            if isinstance(block.address, Mapping) and block.address.get("rev"):
                revs.add(str(block.address["rev"]))
        return revs

    def _invalidated_stats(self) -> dict[str, Any]:
        return {}

    def _build_invalidated_result(
        self,
        document: DomainDocument,
        ctx: ExecutionContext,
        source_keys: tuple[str, ...],
        accountant: CoverageAccountant,
        revoked_hits: list[str],
        epoch_stale: bool,
    ) -> DomainAnalysisResult:
        dag_epoch = max(1, ctx.gate_epoch)
        dag = ProvDagBuilder(gate_epoch=dag_epoch, agent=self.descriptor.family)
        summary_id = f"{self.descriptor.family}:{document.doc_id}:summary"
        dag.add_entity(summary_id, kind="module_summary", address={"doc_id": document.doc_id})
        for rev in revoked_hits:
            dag.add_invalidation(summary_id, "rev_revoked", epoch=dag_epoch, source_rev=rev)
        if epoch_stale:
            dag.add_invalidation(summary_id, "gate_epoch_mismatch", epoch=dag_epoch)
        for block, bkey in zip(document.blocks, source_keys, strict=False):
            if block.visibility in ("hidden", "ocg_off"):
                accountant.ignore(bkey, "hidden_layer")
            else:
                accountant.gap(bkey)
        return DomainAnalysisResult(
            module=self.descriptor,
            model_sha=self.model.sha256,
            doc_id=document.doc_id,
            entities=(),
            conflicts=(),
            gaps=(
                {
                    "reason": "transitive_lineage_revoked" if revoked_hits else "gate_epoch_stale",
                    "revoked_revs": revoked_hits,
                    "gate_epoch": ctx.gate_epoch,
                },
            ),
            provenance_dag=dag.build(),
            coverage_accounting=accountant.finalize(compress=True),
            invalidated=True,
            stats={
                **self._invalidated_stats(),
                "revoked_revs": revoked_hits,
                "invalidated": True,
            },
        )

    @abstractmethod
    def extract(self, document: DomainDocument, work: WorkContext) -> None:
        """Subclass hook populating `work.entities`, `work.conflicts`, `work.gaps`, `work.stats`."""

    def analyze(
        self,
        document: DomainDocument,
        *,
        ctx: ExecutionContext | None = None,
        **compat_kwargs: Any,
    ) -> DomainAnalysisResult:
        eff_ctx = _resolve_execution_context(ctx, compat_kwargs)
        source_keys = tuple(self._block_key(b) for b in document.blocks)
        accountant = CoverageAccountant(source_keys)

        doc_revs = self._collect_document_revs(document)
        revoked_hits = sorted(doc_revs & set(eff_ctx.revoked_revs))
        epoch_stale = eff_ctx.expected_epoch is not None and eff_ctx.gate_epoch != eff_ctx.expected_epoch
        if revoked_hits or epoch_stale:
            return self._build_invalidated_result(document, eff_ctx, source_keys, accountant, revoked_hits, epoch_stale)

        dag_epoch = max(1, eff_ctx.gate_epoch)
        work = WorkContext(
            document=document,
            ctx=eff_ctx,
            accountant=accountant,
            dag=ProvDagBuilder(gate_epoch=dag_epoch, agent=self.descriptor.family),
            source_keys=source_keys,
        )
        self.extract(document, work)

        for block, bkey in zip(document.blocks, source_keys, strict=False):
            if not work.accountant.has_seen(bkey):
                reason = "hidden_layer" if block.visibility in ("hidden", "ocg_off") else "non_content"
                work.accountant.ignore(bkey, reason)

        if eff_ctx.validate_outputs:
            for entity in work.entities:
                self.validate_entity(entity)

        return DomainAnalysisResult(
            module=self.descriptor,
            model_sha=self.model.sha256,
            doc_id=document.doc_id,
            entities=tuple(work.entities),
            conflicts=tuple(work.conflicts),
            gaps=tuple(work.gaps),
            escalations=tuple(work.escalations),
            provenance_dag=work.dag.build(),
            coverage_accounting=work.accountant.finalize(compress=True),
            schema_cache_hits=work.schema_cache_hits,
            invalidated=False,
            stats=dict(work.stats),
        )

    def _fit_weights(
        self,
        examples: Sequence[Mapping[str, Any]],
        options: TuneOptions,
    ) -> Mapping[str, Any]:
        _ = (examples, options)
        return dict(self.model.weights)

    def _on_model_updated(self) -> None:
        return None

    def tune(
        self,
        examples: Sequence[Mapping[str, Any]],
        *,
        new_version: str,
        options: TuneOptions | None = None,
        **compat_kwargs: Any,
    ) -> DomainModelArtifact:
        eff_opts = _resolve_tune_options(options, compat_kwargs)
        guard_domain_training_cohort(examples, reserved_families=eff_opts.reserved_families)
        fitted_weights = self._fit_weights(examples, eff_opts)
        new_weights = with_training_lineage(fitted_weights, examples)
        target_weights_dir = str(eff_opts.weights_dir) if eff_opts.weights_dir is not None else self.model.weights_dir
        self.model = DomainModelArtifact.create(
            self.descriptor.family,
            new_version,
            new_weights,
            weights_dir=target_weights_dir,
        )
        self._on_model_updated()
        return self.model
