"""Separate evaluation harness for D12 domain modules over DB documents (D15)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from adapters.extensions.base import DomainDocument, DomainModule


def evaluate_domain_module(
    module: DomainModule,
    cases: Sequence[tuple[DomainDocument, Mapping[str, Any]]],
) -> dict[str, Any]:
    """Measures domain module accuracy independently from core synthesis accuracy.

    Enforces D15 family split hygiene (no family overlap across cohorts).
    """
    seen_families: dict[str, str] = {}
    entity_exact = 0
    entity_total = 0
    conflict_hits = 0
    conflict_expected = 0
    details: list[dict[str, Any]] = []

    lineage = module.model.weights.get("_lineage") or {}
    trained_families = frozenset(str(f) for f in (lineage.get("families") or ()))

    for doc, expected in cases:
        if doc.cohort not in ("validation", "holdout"):
            raise ValueError(f"eval_cohort_invalid:{doc.family_id}:{doc.cohort}")
        if doc.family_id in trained_families:
            raise ValueError(f"eval_family_trained:{doc.family_id}")
        prev = seen_families.get(doc.family_id)
        if prev is not None and prev != doc.cohort:
            raise ValueError(f"family_split_leak:{doc.family_id}:{prev}!={doc.cohort}")
        seen_families[doc.family_id] = doc.cohort

        result = module.analyze(doc)
        exp_count = int(expected.get("entity_count", len(result.entities)))
        act_count = len(result.entities)
        entity_total += 1
        matched = act_count == exp_count
        if matched:
            entity_exact += 1

        exp_conflicts = int(expected.get("conflict_count", 0))
        if exp_conflicts > 0:
            conflict_expected += 1
            if len(result.conflicts) >= exp_conflicts:
                conflict_hits += 1

        details.append(
            {
                "doc_id": doc.doc_id,
                "family_id": doc.family_id,
                "cohort": doc.cohort,
                "expected_entities": exp_count,
                "actual_entities": act_count,
                "matched": matched,
                "conflicts": len(result.conflicts),
                "gaps": len(result.gaps),
            }
        )

    return {
        "module": module.descriptor.family,
        "rules_version": module.descriptor.rules_version,
        "model_sha": module.model.sha256,
        "cases": entity_total,
        "entity_exact_match_rate": round(entity_exact / entity_total, 4) if entity_total else 0.0,
        "conflict_recall": round(conflict_hits / conflict_expected, 4) if conflict_expected else 1.0,
        "details": details,
    }
