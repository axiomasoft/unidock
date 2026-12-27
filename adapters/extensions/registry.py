"""Orchestrator registry and seed.sql generation/verification for detachable D12 extensions."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
from typing import Any

from adapters.extensions.base import (
    AgentResolver,
    DomainAnalysisResult,
    DomainDocument,
    DomainModelArtifact,
    DomainModule,
    DomainModuleDescriptor,
    guard_domain_training_cohort,
)
from adapters.extensions.module_base import BaseDomainModule, ExecutionContext, TuneOptions


@dataclass(frozen=True)
class SeedVerificationReceipt:
    """Typed receipt verifying `seed.sql` matches a module's `DomainModuleDescriptor`."""

    verified: bool
    family: str
    spec_sha256: str | None
    payload: str | None = None
    errors: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "verified": self.verified,
            "family": self.family,
            "spec_sha256": self.spec_sha256,
            "payload": self.payload,
            "errors": list(self.errors),
        }


def _extract_sql_sha256_payloads(sql_text: str) -> list[str]:
    marker = "sha256(convert_to('"
    end_marker = "', 'UTF8'))"
    payloads: list[str] = []
    pos = 0
    while True:
        start = sql_text.find(marker, pos)
        if start < 0:
            break
        body_start = start + len(marker)
        end = sql_text.find(end_marker, body_start)
        if end < 0:
            break
        payloads.append(sql_text[body_start:end])
        pos = end + len(end_marker)
    return payloads


def generate_seed_sql(
    descriptor: DomainModuleDescriptor,
    *,
    domain: str | None = None,
    manifest_extra: Mapping[str, Any] | None = None,
    comment: str | None = None,
) -> str:
    """Generates canonical idempotent `seed.sql` for `lib_handler` and `pol_extension_registration`."""
    manifest: dict[str, Any] = {
        "domain": domain or descriptor.family,
        "narrowing_only": descriptor.narrowing_only,
    }
    if manifest_extra:
        manifest.update(manifest_extra)
    manifest_json = json.dumps(manifest, ensure_ascii=False, separators=(",", ":"))
    payload = json.dumps(
        [
            "d12-ext/1",
            descriptor.family,
            descriptor.version,
            "domain_module",
            descriptor.rules_version,
            descriptor.result_schema,
            manifest,
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    header = comment or f"-- Idempotent D12 extension seed for {descriptor.family}."
    return (
        f"{header}\n"
        "BEGIN;\n"
        "SET LOCAL ROLE fs_owner;\n"
        "SET LOCAL search_path = fs, pg_catalog, pg_temp;\n\n"
        "INSERT INTO lib_handler (spec, family, version, kind, manifest, status)\n"
        "VALUES (\n"
        f"    sha256(convert_to('{payload}', 'UTF8')),\n"
        f"    '{descriptor.family}',\n"
        f"    '{descriptor.version}',\n"
        "    'profile',\n"
        f"    '{manifest_json}'::jsonb,\n"
        "    'enabled'\n"
        ")\n"
        "ON CONFLICT (spec) DO NOTHING;\n\n"
        "INSERT INTO pol_extension_registration "
        "(spec, family, version, kind, rules_version, result_schema, narrowing_only, registered_by)\n"
        "VALUES (\n"
        f"    sha256(convert_to('{payload}', 'UTF8')),\n"
        f"    '{descriptor.family}',\n"
        f"    '{descriptor.version}',\n"
        "    'domain_module',\n"
        f"    '{descriptor.rules_version}',\n"
        f"    '{descriptor.result_schema}',\n"
        "    true,\n"
        "    'seed'\n"
        ")\n"
        "ON CONFLICT (spec) DO NOTHING;\n\n"
        "COMMIT;\n"
    )


def _validate_seed_payload_fields(
    descriptor: DomainModuleDescriptor,
    raw_payload: str,
    sql_text: str,
    errors: list[str],
) -> None:
    try:
        parsed = json.loads(raw_payload)
    except ValueError as exc:
        errors.append(f"invalid_payload_json:{exc}")
        return
    if not isinstance(parsed, list) or len(parsed) != 7:
        errors.append("invalid_payload_structure")
        return
    expected_prefix = [
        "d12-ext/1",
        descriptor.family,
        descriptor.version,
        "domain_module",
        descriptor.rules_version,
        descriptor.result_schema,
    ]
    if parsed[:6] != expected_prefix:
        errors.append(f"payload_descriptor_mismatch:{parsed[:6]}!={expected_prefix}")
    manifest = parsed[6]
    if not isinstance(manifest, dict):
        errors.append("manifest_not_object")
        return
    if manifest.get("narrowing_only") is not True:
        errors.append("manifest_narrowing_only_required")
    if manifest.get("allow_corpus_scan", False) is not False:
        errors.append("manifest_corpus_scan_forbidden")
    manifest_json = json.dumps(manifest, ensure_ascii=False, separators=(",", ":"))
    if f"'{manifest_json}'::jsonb" not in sql_text:
        errors.append("lib_handler_manifest_drift")


def verify_seed_sql(descriptor: DomainModuleDescriptor, sql_text: str) -> SeedVerificationReceipt:
    """Verifies `seed.sql` has matching canonical SHA-256 spec payloads for both seed tables."""
    errors: list[str] = []
    for required_clause in (
        "INSERT INTO lib_handler",
        "INSERT INTO pol_extension_registration",
        "ON CONFLICT (spec) DO NOTHING",
        f"'{descriptor.family}'",
        f"'{descriptor.version}'",
        f"'{descriptor.rules_version}'",
        f"'{descriptor.result_schema}'",
    ):
        if required_clause not in sql_text:
            errors.append(f"missing_clause:{required_clause}")

    payloads = _extract_sql_sha256_payloads(sql_text)
    if len(payloads) < 2:
        errors.append(f"expected_two_sha256_payloads:found={len(payloads)}")
        return SeedVerificationReceipt(False, descriptor.family, None, None, tuple(errors))
    if len(set(payloads)) != 1:
        errors.append("divergent_sha256_payloads")
    raw_payload = payloads[0]
    _validate_seed_payload_fields(descriptor, raw_payload, sql_text, errors)
    spec_sha = hashlib.sha256(raw_payload.encode("utf-8")).hexdigest()
    return SeedVerificationReceipt(
        verified=not errors,
        family=descriptor.family,
        spec_sha256=spec_sha,
        payload=raw_payload,
        errors=tuple(errors),
    )


class DomainOrchestrator:
    """Registry orchestrating registration, execution, schema validation, and D15 tuning."""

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

    def _effective_ctx(
        self,
        ctx: ExecutionContext | None,
        agent_resolver: AgentResolver | None,
        validate_outputs: bool | None,
    ) -> ExecutionContext:
        base = ctx or ExecutionContext()
        eff_resolver = agent_resolver if agent_resolver is not None else base.agent_resolver
        eff_validate = validate_outputs if validate_outputs is not None else base.validate_outputs
        if eff_resolver is base.agent_resolver and eff_validate == base.validate_outputs:
            return base
        return ExecutionContext(
            revoked_revs=base.revoked_revs,
            gate_epoch=base.gate_epoch,
            expected_epoch=base.expected_epoch,
            agent_resolver=eff_resolver,
            validate_outputs=eff_validate,
        )

    def _run_module(self, mod: DomainModule, document: DomainDocument, eff_ctx: ExecutionContext) -> DomainAnalysisResult:
        if isinstance(mod, BaseDomainModule):
            return mod.analyze(document, ctx=eff_ctx)
        res = mod.analyze(document, agent_resolver=eff_ctx.agent_resolver)
        if eff_ctx.validate_outputs:
            validate_fn = getattr(mod, "validate_entity", None)
            if not callable(validate_fn):
                raise ValueError(f"missing_output_schema:{mod.descriptor.family}")
            for ent in res.entities:
                validate_fn(ent)
        return res

    def run(
        self,
        family: str,
        document: DomainDocument,
        *,
        ctx: ExecutionContext | None = None,
        agent_resolver: AgentResolver | None = None,
        validate_outputs: bool | None = None,
    ) -> DomainAnalysisResult:
        eff_ctx = self._effective_ctx(ctx, agent_resolver, validate_outputs)
        return self._run_module(self.get(family), document, eff_ctx)

    def run_all(
        self,
        document: DomainDocument,
        *,
        ctx: ExecutionContext | None = None,
        agent_resolver: AgentResolver | None = None,
        validate_outputs: bool | None = None,
    ) -> dict[str, DomainAnalysisResult]:
        eff_ctx = self._effective_ctx(ctx, agent_resolver, validate_outputs)
        return {
            family: self._run_module(mod, document, eff_ctx)
            for family, mod in sorted(self._modules.items())
        }

    def tune(
        self,
        family: str,
        examples: Sequence[Mapping[str, Any]],
        *,
        new_version: str,
        options: TuneOptions | None = None,
        reserved_families: frozenset[str] | set[str] | Sequence[str] = frozenset(),
        weights_dir: Path | str | None = None,
    ) -> DomainModelArtifact:
        base = options or TuneOptions()
        eff_reserved = tuple(sorted(set(base.reserved_families) | {str(f) for f in reserved_families if f}))
        eff_wdir = weights_dir if weights_dir is not None else base.weights_dir
        eff_opts = TuneOptions(weights_dir=eff_wdir, reserved_families=eff_reserved)
        guard_domain_training_cohort(examples, reserved_families=eff_opts.reserved_families)
        mod = self.get(family)
        if isinstance(mod, BaseDomainModule):
            return mod.tune(examples, new_version=new_version, options=eff_opts)
        return mod.tune(examples, new_version=new_version)
