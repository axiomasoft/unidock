"""Domain-neutral contract for detachable D12 extensions over synthesized DB observations.

Contains ZERO domain keywords, schemas, or regexes (no estimates, TZ, VAT, or equipment logic).
Concrete modules live outside the core package in top-level `extensions/<name>/`.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
import hashlib
import json
from pathlib import Path
from typing import Any

_ALLOWED_TRAIN_COHORTS = frozenset({"train", "synthetic", "development"})


@dataclass(frozen=True)
class NumericObservation:
    """1-to-1 projection of PostgreSQL `fs.srch_observation_number`."""

    raw_lexeme: str
    value: Decimal
    unit: str | None = None
    dimension_group: int | None = None

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> "NumericObservation":
        return cls(
            raw_lexeme=str(raw["raw_lexeme"]),
            value=Decimal(str(raw["value"])),
            unit=str(raw["unit"]) if raw.get("unit") is not None else None,
            dimension_group=int(raw["dimension_group"]) if raw.get("dimension_group") is not None else None,
        )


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


@dataclass(frozen=True)
class DomainDocument:
    doc_id: str
    blocks: tuple[DomainBlock, ...]
    family_id: str = "unknown"
    cohort: str = "unknown"
    source_sha: str | None = None

    @classmethod
    def from_reference_snapshot(cls, snapshot: Mapping[str, Any]) -> "DomainDocument":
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
                        address={"db_anchor": b.get("db_anchor"), "page": pno, "block_id": b["block_id"]},
                        table=dict(b["table"]) if b.get("table") else None,
                        visibility=str(b.get("visibility", "visible")),
                        logical_page=logical,
                        numbers=nums,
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
    ) -> "DomainDocument":
        blocks: list[DomainBlock] = []
        for idx, item in enumerate(items, 1):
            addr = dict(item.get("address") or {})
            val = dict(item.get("value") or {})
            page = int(val.get("page") or idx)
            logical = int(val["logical_page"]) if val.get("logical_page") is not None else None
            nums = tuple(NumericObservation.from_mapping(n) for n in val.get("numbers", ()))
            blocks.append(
                DomainBlock(
                    block_id=str(val.get("block_id") or addr.get("ref") or f"b{idx}"),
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
    ) -> "DomainModelArtifact":
        raw = json.dumps(dict(weights), sort_keys=True, ensure_ascii=False).encode("utf-8")
        return cls(
            module_family=module_family,
            version=version,
            weights=json.loads(raw.decode("utf-8")),
            sha256=hashlib.sha256(raw).hexdigest(),
            weights_dir=weights_dir,
        )

    @classmethod
    def from_json_file(cls, path: Path | str) -> "DomainModelArtifact":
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

    def to_dict(self) -> dict[str, Any]:
        return {
            "module": {
                "family": self.module.family,
                "version": self.module.version,
                "rules_version": self.module.rules_version,
                "result_schema": self.module.result_schema,
                "narrowing_only": self.module.narrowing_only,
            },
            "model_sha": self.model_sha,
            "doc_id": self.doc_id,
            "entities": list(self.entities),
            "conflicts": list(self.conflicts),
            "gaps": list(self.gaps),
            "escalations": [e.to_dict() for e in self.escalations],
            "stats": dict(self.stats),
        }


def guard_domain_training_cohort(examples: Sequence[Mapping[str, Any]]) -> None:
    """Fail closed if domain tuning touches holdout/regression/unknown families (D15)."""
    seen_family: dict[str, str] = {}
    for ex in examples:
        family = str(ex.get("family_id", "")).strip()
        cohort = str(ex.get("cohort", "unknown"))
        if not family:
            raise ValueError("missing_family_id")
        if cohort not in _ALLOWED_TRAIN_COHORTS:
            raise ValueError(f"domain_cohort_leak:{family}:{cohort}")
        prev = seen_family.get(family)
        if prev is not None and prev != cohort:
            raise ValueError(f"domain_family_conflict:{family}:{prev}!={cohort}")
        seen_family[family] = cohort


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
