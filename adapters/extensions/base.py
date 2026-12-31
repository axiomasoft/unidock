"""Domain-neutral contract for detachable D12 extensions over synthesized DB observations.

Contains ZERO domain keywords, schemas, or regexes (no estimates, TZ, VAT, or equipment logic).
Concrete modules live outside the core package in top-level `extensions/<name>/`.
"""

from __future__ import annotations

import hashlib
import json
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

_ALLOWED_TRAIN_COHORTS = frozenset({"train", "synthetic", "development"})
_UNLABELED_FAMILIES = frozenset({"", "unknown"})


def _checked_address(raw: Any) -> dict[str, Any] | None:
    if not raw:
        return None
    from adapters.host.sdk import validate_address

    return validate_address(raw)


@dataclass(frozen=True)
class NumericObservation:
    """1-to-1 projection of PostgreSQL `fs.srch_observation_number`."""

    raw_lexeme: str
    value: Decimal
    unit: str | None = None
    dimension_group: int | None = None

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> NumericObservation:
        return cls(
            raw_lexeme=str(raw["raw_lexeme"]),
            value=Decimal(str(raw["value"])),
            unit=str(raw["unit"]) if raw.get("unit") is not None else None,
            dimension_group=int(raw["dimension_group"]) if raw.get("dimension_group") is not None else None,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_lexeme": self.raw_lexeme,
            "value": str(self.value),
            "unit": self.unit,
            "dimension_group": self.dimension_group,
        }


@dataclass(frozen=True)
class DomainBlock:
    block_id: str
    page: int
    role: str
    text: str
    address: dict[str, Any] | None = None
    table: dict[str, Any] | None = None
    visibility: str = "visible"
    logical_page: int | None = None
    numbers: tuple[NumericObservation, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "block_id": self.block_id,
            "page": self.page,
            "role": self.role,
            "text": self.text,
            "address": dict(self.address) if self.address is not None else None,
            "table": dict(self.table) if self.table is not None else None,
            "visibility": self.visibility,
            "logical_page": self.logical_page,
            "numbers": [n.to_dict() for n in self.numbers],
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> DomainBlock:
        nums = tuple(NumericObservation.from_mapping(n) for n in raw.get("numbers") or ())
        return cls(
            block_id=str(raw["block_id"]),
            page=int(raw["page"]),
            role=str(raw["role"]),
            text=str(raw.get("text", "")),
            address=dict(raw["address"]) if isinstance(raw.get("address"), Mapping) else None,
            table=dict(raw["table"]) if isinstance(raw.get("table"), Mapping) else None,
            visibility=str(raw.get("visibility", "visible")),
            logical_page=int(raw["logical_page"]) if raw.get("logical_page") is not None else None,
            numbers=nums,
            metadata=dict(raw.get("metadata") or {}),
        )


@dataclass(frozen=True)
class DomainDocument:
    doc_id: str
    blocks: tuple[DomainBlock, ...]
    family_id: str = "unknown"
    cohort: str = "unknown"
    source_sha: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "doc_id": self.doc_id,
            "family_id": self.family_id,
            "cohort": self.cohort,
            "source_sha": self.source_sha,
            "blocks": [b.to_dict() for b in self.blocks],
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> DomainDocument:
        return cls(
            doc_id=str(raw["doc_id"]),
            blocks=tuple(DomainBlock.from_mapping(b) for b in raw.get("blocks") or ()),
            family_id=str(raw.get("family_id", "unknown")),
            cohort=str(raw.get("cohort", "unknown")),
            source_sha=str(raw["source_sha"]) if raw.get("source_sha") is not None else None,
        )

    @classmethod
    def from_reference_snapshot(cls, snapshot: Mapping[str, Any]) -> DomainDocument:
        blocks: list[DomainBlock] = []
        for page in snapshot.get("pages", []):
            pno = int(page["page"])
            logical = int(page["logical_page"]) if page.get("logical_page") is not None else None
            for b in page.get("blocks", []):
                nums = tuple(NumericObservation.from_mapping(n) for n in b.get("numbers", ()))
                blocks.append(
                    DomainBlock(
                        block_id=str(b["block_id"]),
                        page=pno,
                        role=str(b["role"]),
                        text=str(b.get("text", "")),
                        address=_checked_address(b.get("address")),
                        table=dict(b["table"]) if b.get("table") else None,
                        visibility=str(b.get("visibility", "visible")),
                        logical_page=logical,
                        numbers=nums,
                        metadata={"db_anchor": b.get("db_anchor"), "page": pno, "block_id": b["block_id"]},
                    )
                )
        return cls(
            doc_id=str(snapshot["snapshot_id"]),
            blocks=tuple(blocks),
            family_id=str(snapshot.get("family_id", "unknown")),
            cohort=str(snapshot.get("cohort", "unknown")),
            source_sha=snapshot.get("source_sha"),
        )

    @classmethod
    def from_host_items(
        cls,
        doc_id: str,
        items: Sequence[Mapping[str, Any]],
        *,
        family_id: str = "unknown",
        cohort: str = "unknown",
    ) -> DomainDocument:
        blocks: list[DomainBlock] = []
        for idx, item in enumerate(items, 1):
            addr = _checked_address(item.get("address"))
            val = dict(item.get("value") or {})
            page = int(val.get("page") or idx)
            logical = int(val["logical_page"]) if val.get("logical_page") is not None else None
            nums = tuple(NumericObservation.from_mapping(n) for n in val.get("numbers", ()))
            blocks.append(
                DomainBlock(
                    block_id=str(val.get("block_id") or (addr or {}).get("ref") or f"b{idx}"),
                    page=page,
                    role=str(val.get("role") or "paragraph"),
                    text=str(val.get("text") or ""),
                    address=addr,
                    table=dict(val["table"]) if isinstance(val.get("table"), dict) else None,
                    visibility=str(val.get("visibility") or "visible"),
                    logical_page=logical,
                    numbers=nums,
                    metadata=val,
                )
            )
        return cls(doc_id=doc_id, blocks=tuple(blocks), family_id=family_id, cohort=cohort)


@dataclass(frozen=True)
class DomainModelArtifact:
    """External versioned model config + optional trainable AI/Tesseract weights directory."""

    module_family: str
    version: str
    weights: dict[str, Any]
    sha256: str
    weights_dir: str | None = None

    @classmethod
    def create(
        cls,
        module_family: str,
        version: str,
        weights: Mapping[str, Any],
        *,
        weights_dir: str | None = None,
    ) -> DomainModelArtifact:
        raw = json.dumps(dict(weights), sort_keys=True, ensure_ascii=False).encode("utf-8")
        return cls(
            module_family=module_family,
            version=version,
            weights=json.loads(raw.decode("utf-8")),
            sha256=hashlib.sha256(raw).hexdigest(),
            weights_dir=weights_dir,
        )

    @classmethod
    def from_json_file(cls, path: Path | str) -> DomainModelArtifact:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls.create(
            module_family=str(data["module_family"]),
            version=str(data["version"]),
            weights=dict(data["weights"]),
            weights_dir=data.get("weights_dir"),
        )

    def to_json_file(self, path: Path | str) -> Path:
        target = Path(path)
        payload = {
            "module_family": self.module_family,
            "version": self.version,
            "weights_dir": self.weights_dir,
            "sha256": self.sha256,
            "weights": self.weights,
        }
        target.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        return target

    def model_bundle_manifest(
        self,
        *,
        feature_schema: Sequence[str] = (),
        label_space: Sequence[str] = (),
        rss_limit_mib: int = 256,
        runtime_profile: str = "offline_cpu_fallback",
    ) -> dict[str, Any]:
        """Builds the DomainModule v2 `model_bundle` descriptor with SHA-256 hashes."""
        feat_raw = json.dumps(sorted(str(x) for x in feature_schema), ensure_ascii=False).encode("utf-8")
        lbl_raw = json.dumps(sorted(str(x) for x in label_space), ensure_ascii=False).encode("utf-8")
        return {
            "weights_sha256": self.sha256,
            "feature_schema_hash": hashlib.sha256(feat_raw).hexdigest(),
            "label_space_hash": hashlib.sha256(lbl_raw).hexdigest(),
            "rss_limit_mib": int(rss_limit_mib),
            "max_retries": 0,
            "runtime_profile": runtime_profile,
        }


@dataclass(frozen=True)
class DomainEscalationRequest:
    """Emitted when an extension's structural/model confidence is below threshold."""

    target_id: str
    reason: str
    page: int
    block_id: str
    confidence: float
    payload: dict[str, Any]
    address: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_id": self.target_id,
            "reason": self.reason,
            "page": self.page,
            "block_id": self.block_id,
            "confidence": round(self.confidence, 4),
            "payload": self.payload,
            "address": self.address,
        }


AgentResolver = Callable[[DomainEscalationRequest], dict[str, Any] | None]


@dataclass(frozen=True)
class DomainModuleDescriptor:
    family: str
    version: str
    rules_version: str
    result_schema: str
    narrowing_only: bool = True
    contract_version: str = "domain-module/2"
    allow_corpus_scan: bool = False
    max_input_scope: str = "explicit_rev_list_only"
    rss_limit_mib: int = 256

    def __post_init__(self) -> None:
        if not self.narrowing_only:
            raise ValueError(f"narrowing_only_required:{self.family}")
        if self.allow_corpus_scan:
            raise ValueError(f"corpus_scan_forbidden:{self.family}")
        if self.max_input_scope != "explicit_rev_list_only":
            raise ValueError(f"invalid_input_scope:{self.family}:{self.max_input_scope}")
        if self.rss_limit_mib < 1 or self.rss_limit_mib > 256:
            raise ValueError(f"invalid_rss_limit_mib:{self.family}:{self.rss_limit_mib}")


@dataclass(frozen=True)
class DomainAnalysisResult:
    module: DomainModuleDescriptor
    model_sha: str
    doc_id: str
    entities: tuple[dict[str, Any], ...] = ()
    conflicts: tuple[dict[str, Any], ...] = ()
    gaps: tuple[dict[str, Any], ...] = ()
    escalations: tuple[DomainEscalationRequest, ...] = ()
    stats: dict[str, Any] = field(default_factory=dict)
    provenance_dag: dict[str, Any] | None = None
    coverage_accounting: dict[str, Any] | None = None
    calibration_certificate: dict[str, Any] | None = None
    schema_cache_hits: int = 0
    invalidated: bool = False

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "module": {
                "family": self.module.family,
                "version": self.module.version,
                "rules_version": self.module.rules_version,
                "result_schema": self.module.result_schema,
                "narrowing_only": self.module.narrowing_only,
                "contract_version": self.module.contract_version,
                "allow_corpus_scan": self.module.allow_corpus_scan,
                "max_input_scope": self.module.max_input_scope,
                "rss_limit_mib": self.module.rss_limit_mib,
            },
            "model_sha": self.model_sha,
            "doc_id": self.doc_id,
            "entities": list(self.entities),
            "conflicts": list(self.conflicts),
            "gaps": list(self.gaps),
            "escalations": [e.to_dict() for e in self.escalations],
            "stats": dict(self.stats),
            "schema_cache_hits": self.schema_cache_hits,
            "invalidated": self.invalidated,
        }
        if self.provenance_dag is not None:
            out["provenance_dag"] = dict(self.provenance_dag)
        if self.coverage_accounting is not None:
            out["coverage_accounting"] = dict(self.coverage_accounting)
        if self.calibration_certificate is not None:
            out["calibration_certificate"] = dict(self.calibration_certificate)
        return out


def guard_family_cohorts(
    rows: Sequence[Mapping[str, Any]],
    *,
    family_key: str,
    allowed: frozenset[str],
    reserved: frozenset[str] | set[str] = frozenset(),
    error_prefix: str = "domain_cohort_leak",
    conflict_prefix: str = "domain_family_conflict",
) -> dict[str, int]:
    """Fail closed if any family is missing/unknown, reserved, or overlaps cohorts (D15)."""
    seen_family: dict[str, str] = {}
    counts: dict[str, int] = {}
    reserved_set = frozenset(reserved)
    for row in rows:
        family = str(row.get(family_key, "")).strip()
        cohort = str(row.get("cohort", "unknown"))
        if family in _UNLABELED_FAMILIES:
            raise ValueError("missing_family_id")
        if family in reserved_set:
            raise ValueError(f"domain_family_reserved:{family}")
        if cohort not in allowed:
            raise ValueError(f"{error_prefix}:{family}:{cohort}")
        prev = seen_family.get(family)
        if prev is not None and prev != cohort:
            raise ValueError(f"{conflict_prefix}:{family}:{prev}!={cohort}")
        seen_family[family] = cohort
        counts[cohort] = counts.get(cohort, 0) + 1
    return counts


def guard_domain_training_cohort(
    examples: Sequence[Mapping[str, Any]],
    *,
    reserved_families: frozenset[str] | set[str] | Sequence[str] = frozenset(),
) -> None:
    """Fail closed if domain tuning touches holdout/regression/unknown/reserved families (D15)."""
    guard_family_cohorts(
        examples,
        family_key="family_id",
        allowed=_ALLOWED_TRAIN_COHORTS,
        reserved=frozenset(reserved_families),
    )


def with_training_lineage(
    weights: Mapping[str, Any],
    examples: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Records trained families and cohorts inside model weights for D15 eval verification."""
    prev = weights.get("_lineage") or {}
    families = set(prev.get("families") or ()) | {str(ex["family_id"]) for ex in examples if ex.get("family_id")}
    cohorts = set(prev.get("cohorts") or ()) | {str(ex["cohort"]) for ex in examples if ex.get("cohort")}
    return {
        **weights,
        "_lineage": {
            "families": sorted(families),
            "cohorts": sorted(cohorts),
        },
    }


class DomainModule(ABC):
    descriptor: DomainModuleDescriptor
    model: DomainModelArtifact

    @abstractmethod
    def analyze(
        self,
        document: DomainDocument,
        *,
        agent_resolver: AgentResolver | None = None,
    ) -> DomainAnalysisResult: ...

    @abstractmethod
    def tune(self, examples: Sequence[Mapping[str, Any]], *, new_version: str) -> DomainModelArtifact: ...
