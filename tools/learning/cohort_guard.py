"""Single source of truth for D15 family_id cohort isolation, leakage guards, and admission tiers."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.common.reference_review import individual_gold
from adapters.extensions.base import guard_family_cohorts
from tools.eval.snapshots import (
    ModelVisaPolicy,
    filter_approved_gold,
    filter_model_verified_silver,
    load_archive,
    reserved_families,
)

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_VALIDATION_SNAPSHOTS = ROOT / "corpus/snapshots"

ALLOWED_TRAINING_COHORTS: frozenset[str] = frozenset({"synthetic", "development"})
ALLOWED_MANIFEST_TRAINING_COHORTS: frozenset[str] = frozenset({"synthetic", "development", "train"})
PROTECTED_COHORTS: frozenset[str] = frozenset({"regression", "evaluation", "holdout", "unknown"})
HUMAN_GOLD_ADMISSIONS: frozenset[str] = frozenset({"reviewed-shadow", "human-gold-reviewed"})
ALL_ADMISSIONS: frozenset[str] = frozenset(
    {"synthetic-shadow", "model-silver-shadow", "reviewed-shadow", "human-gold-reviewed"}
)
_UNLABELED_FAMILIES: frozenset[str] = frozenset({"", "unknown"})

__all__ = [
    "ALL_ADMISSIONS",
    "ALLOWED_MANIFEST_TRAINING_COHORTS",
    "ALLOWED_TRAINING_COHORTS",
    "DEFAULT_VALIDATION_SNAPSHOTS",
    "HUMAN_GOLD_ADMISSIONS",
    "PROTECTED_COHORTS",
    "classify_dataset_admission",
    "extract_family_id",
    "filter_visa_eligible_snapshots",
    "guard_reference_review",
    "guard_training_rows",
    "guard_validation_disjoint",
]


def extract_family_id(row: Mapping[str, Any]) -> str:
    """Extract mandatory non-empty `family_id` (or legacy `family`) fail-closed."""
    fam = str(row.get("family_id") or row.get("family") or "").strip()
    if fam.lower() in _UNLABELED_FAMILIES:
        raise ValueError("missing_family_id")
    return fam


def guard_training_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    allowed_cohorts: frozenset[str] = ALLOWED_TRAINING_COHORTS,
    default_cohort: str | None = None,
    reserved_family_ids: Iterable[str] = (),
    require_family_id: bool = True,
    error_prefix: str = "cohort_leak",
    conflict_prefix: str = "family_cohort_conflict",
    reserved_prefix: str = "validation_family_leak",
) -> dict[str, int]:
    """Fail closed on missing family_id, cohort leaks, cross-cohort overlap, or reserved families."""
    if not rows:
        return {}
    reserved_set = frozenset(str(f).strip() for f in reserved_family_ids if str(f).strip())
    normalized: list[dict[str, str]] = []
    for idx, row in enumerate(rows):
        raw_fam = str(row.get("family_id") or row.get("family") or "").strip()
        fam = extract_family_id(row) if require_family_id else (raw_fam or f"__row_{idx}")
        if fam in reserved_set:
            raise ValueError(f"{reserved_prefix}:{fam}")
        cohort = str(row.get("cohort") or default_cohort or "").strip().lower()
        normalized.append({"family": fam, "cohort": cohort or "unknown"})
    return guard_family_cohorts(
        normalized,
        family_key="family",
        allowed=allowed_cohorts,
        reserved=frozenset(),
        error_prefix=error_prefix,
        conflict_prefix=conflict_prefix,
    )


def guard_validation_disjoint(
    train_families: Iterable[str],
    validation_snapshots_dir: Path | None = DEFAULT_VALIDATION_SNAPSHOTS,
    *,
    reserved_family_ids: Iterable[str] = (),
    error_prefix: str = "validation_family_leak",
) -> dict[str, Any]:
    """Fail closed if any training family overlaps validation/holdout families."""
    reserved = {str(f).strip() for f in reserved_family_ids if str(f).strip()}
    if validation_snapshots_dir is not None and Path(validation_snapshots_dir).is_dir():
        val_snaps = load_archive(Path(validation_snapshots_dir), recursive=True)
        reserved |= set(reserved_families(val_snaps))
    train_set = {str(f).strip() for f in train_families if str(f).strip()}
    overlap = sorted(train_set & reserved)
    if overlap:
        raise ValueError(f"{error_prefix}:{overlap[:10]}")
    return {
        "train_families": len(train_set),
        "reserved_validation_families": len(reserved),
        "overlap": 0,
    }


def filter_visa_eligible_snapshots(
    candidates: Sequence[Mapping[str, Any]],
    *,
    allow_model_verified_silver: bool = False,
    model_visa_policy: ModelVisaPolicy | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split candidate snapshots into strictly human `gold_verified` vs opted-in model-verified silver."""
    human_gold = filter_approved_gold(candidates)
    gold_ids = {str(s["snapshot_id"]) for s in human_gold}
    model_silver: list[dict[str, Any]] = []
    if allow_model_verified_silver:
        model_silver = [
            snap
            for snap in filter_model_verified_silver(candidates, policy=model_visa_policy)
            if str(snap["snapshot_id"]) not in gold_ids
        ]
    return human_gold, model_silver


def guard_reference_review(row: Mapping[str, Any]) -> None:
    """Apply the per-file rule to flattened reference records, preserving field-level labels."""
    status = str(row.get("status") or "").strip().lower()
    if status == "silver" or (status != "gold_verified" and "review_scope" not in row):
        return
    if row.get("verifier_kind", "human") != "human" or not individual_gold({"status": status, "provenance": row}):
        raise ValueError("unverified_training_row:individual_review_required")


def classify_dataset_admission(manifest: Mapping[str, Any]) -> str:
    """Classify dataset admission tier without conflating human gold and model-silver rows.

    Returns one of:
      - `"synthetic-shadow"`: strictly synthetic cohort
      - `"model-silver-shadow"`: any row carries `verifier_kind == "model"`, `status == "silver"`,
        or `human_verified is False` (or manifest declares `silver_assisted`)
      - `"human-gold-reviewed"`: real rows explicitly verified by human (`verifier_kind == "human"`
        or `human_verified is True`). Reference snapshots additionally require individual sign-off.
      - `"reviewed-shadow"`: explicitly reviewed records (`verifier_kind` in `{dual, reviewed}`
        or `status` in `{reviewed, reviewed_shadow}`)
    """
    cohorts = [str(c).strip().lower() for c in (manifest.get("cohorts") or ()) if str(c).strip()]
    rows = list(manifest.get("rows") or ())
    if not cohorts:
        cohorts = sorted({str(r.get("cohort") or "synthetic").strip().lower() for r in rows} or {"synthetic"})
    if cohorts == ["synthetic"]:
        return "synthetic-shadow"

    for row in rows:
        guard_reference_review(row)

    if manifest.get("silver_assisted") is True:
        return "model-silver-shadow"

    visa_breakdown = manifest.get("visa_breakdown")
    if isinstance(visa_breakdown, Mapping) and int(visa_breakdown.get("model", 0)) > 0:
        return "model-silver-shadow"

    real_rows = [r for r in rows if str(r.get("cohort") or "").strip().lower() != "synthetic"]
    if not real_rows:
        return "synthetic-shadow"

    disallowed_statuses = frozenset({"disputed", "rejected", "revoked", "quarantined", "unreviewed", "failed"})
    all_explicit_human = True
    for row in real_rows:
        vkind = str(row.get("verifier_kind") or "").strip().lower()
        status = str(row.get("status") or "").strip().lower()
        hver = row.get("human_verified")
        if status in disallowed_statuses:
            raise ValueError(f"disallowed_training_row_status:{status}")
        if vkind == "model" or status == "silver" or hver is False:
            return "model-silver-shadow"
        is_explicit_human = (vkind == "human") or (hver is True)
        is_explicit_reviewed = (vkind in ("human", "dual", "reviewed")) or (status in ("reviewed", "reviewed_shadow"))
        if not is_explicit_human and not is_explicit_reviewed:
            raise ValueError("unverified_training_row")
        if not is_explicit_human:
            all_explicit_human = False

    return "human-gold-reviewed" if all_explicit_human else "reviewed-shadow"
