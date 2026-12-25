"""Orchestrator registry for registering, invoking, and tuning detachable D12 extensions."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from adapters.extensions.base import (
    AgentResolver,
    DomainAnalysisResult,
    DomainDocument,
    DomainModelArtifact,
    DomainModule,
    guard_domain_training_cohort,
)


class DomainOrchestrator:
    def __init__(self) -> None:
        self._modules: dict[str, DomainModule] = {}

    def register(self, module: DomainModule, *, replace: bool = False) -> None:
        desc = module.descriptor
        family = desc.family
        if not desc.narrowing_only:
            raise ValueError(f"D12 requires narrowing_only=True for {family}")
        if desc.allow_corpus_scan:
            raise ValueError(f"DomainModule v2 forbids allow_corpus_scan for {family}")
        if desc.max_input_scope != "explicit_rev_list_only":
            raise ValueError(f"DomainModule v2 requires explicit_rev_list_only for {family}")
        if desc.rss_limit_mib > 256:
            raise ValueError(f"DomainModule v2 requires rss_limit_mib <= 256 for {family}")
        if family in self._modules and not replace:
            raise ValueError(f"domain module already registered: {family}")
        self._modules[family] = module

    def list_families(self) -> tuple[str, ...]:
        return tuple(sorted(self._modules))

    def get(self, family: str) -> DomainModule:
        if family not in self._modules:
            raise KeyError(f"unknown domain module: {family}")
        return self._modules[family]

    def run(
        self,
        family: str,
        document: DomainDocument,
        *,
        agent_resolver: AgentResolver | None = None,
    ) -> DomainAnalysisResult:
        return self.get(family).analyze(document, agent_resolver=agent_resolver)

    def run_all(
        self,
        document: DomainDocument,
        *,
        agent_resolver: AgentResolver | None = None,
    ) -> dict[str, DomainAnalysisResult]:
        return {
            family: mod.analyze(document, agent_resolver=agent_resolver)
            for family, mod in sorted(self._modules.items())
        }

    def tune(
        self,
        family: str,
        examples: Sequence[Mapping],
        *,
        new_version: str,
        reserved_families: frozenset[str] | set[str] | Sequence[str] = frozenset(),
    ) -> DomainModelArtifact:
        guard_domain_training_cohort(examples, reserved_families=reserved_families)
        return self.get(family).tune(examples, new_version=new_version)
