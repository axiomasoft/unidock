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


def _family_label(row: Mapping[str, Any]) -> str:
    family = str(row.get("family_id") or "").strip()
    legacy = str(row.get("family") or "").strip()
    if "family_id" in row and "family" in row and family != legacy:
        raise ValueError("family_alias_conflict")
    return family or legacy


def extract_family_id(row: Mapping[str, Any]) -> str:
    """Extract mandatory non-empty `family_id` (or legacy `family`) fail-closed."""
    fam = _family_label(row)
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
    splits: dict[str, str] = {}
    for idx, row in enumerate(rows):
        fam = extract_family_id(row) if require_family_id else (_family_label(row) or f"__row_{idx}")
        split = row.get("split", "train")
        if split not in ("train", "validation"):
            raise ValueError("invalid_training_split")
        if splits.setdefault(fam, split) != split:
            raise ValueError("family_split_conflict")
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
    status = str(row.get("status", "")).strip().lower()
    if status in {"disputed", "rejected", "revoked", "quarantined", "unreviewed", "failed"}:
        raise ValueError(f"disallowed_training_row_status:{status}")
    if status not in {"", "silver", "gold_verified", "reviewed", "reviewed_shadow"}:
        raise ValueError("unverified_training_row")
    if status == "silver" or (status != "gold_verified" and "review_scope" not in row):
        return
    if row.get("verifier_kind", "human") != "human" or not individual_gold({"status": status, "provenance": row}):
        raise ValueError("unverified_training_row:individual_review_required")


def _row_admission(row: Mapping[str, Any], default_cohort: str | None) -> str:
    """Check evidence even when the manifest or another row already forces shadow use."""
    guard_reference_review(row)
    status = str(row.get("status", "")).strip().lower()
    kind = str(row.get("verifier_kind", "")).strip().lower()
    human = row.get("human_verified")
    if kind not in {"", "model", "human", "dual", "reviewed"} or (human is not None and not isinstance(human, bool)):
        raise ValueError("unverified_training_row")
    if kind == "model" or status == "silver" or human is False:
        return "model-silver-shadow"
    cohort = str(row.get("cohort") or default_cohort or "").strip().lower()
    if cohort == "synthetic":
        return "synthetic-shadow"
    if kind == "human" or human is True:
        return "human-gold-reviewed"
    if kind in {"dual", "reviewed"} or status in {"reviewed", "reviewed_shadow"}:
        return "reviewed-shadow"
    raise ValueError("unverified_training_row")


def classify_dataset_admission(manifest: Mapping[str, Any]) -> str:
    """Validate all rows, then take the least trusted evidence among real rows.

    Only a single declared cohort can supply missing row labels in legacy exports.
    A silver summary can restrict a valid dataset but cannot validate any row.
    """
    cohorts = frozenset(str(c).strip().lower() for c in manifest.get("cohorts") or ())
    if not cohorts <= ALLOWED_MANIFEST_TRAINING_COHORTS:
        raise ValueError("cohort_leak")
    default_cohort = next(iter(cohorts)) if len(cohorts) == 1 else None
    rows = list(manifest.get("rows") or ())
    labels = [_row_admission(row, default_cohort) for row in rows]
    tiers = set(labels) - {"synthetic-shadow"}
    fit = {label for row, label in zip(rows, labels, strict=True) if row.get("split", "train") == "train"}
    observed = guard_training_rows(
        rows,
        allowed_cohorts=cohorts or ALLOWED_MANIFEST_TRAINING_COHORTS,
        default_cohort=default_cohort,
        require_family_id=bool(tiers),
    )
    if cohorts and cohorts != {"synthetic"} and cohorts != observed.keys():
        raise ValueError("training_cohort_mismatch")
    if not tiers:
        # Some synthetic trainers store samples separately from the manifest.
        return "synthetic-shadow"

    visas = manifest.get("visa_breakdown", {})
    assisted = manifest.get("silver_assisted", False)
    if not isinstance(visas, Mapping) or not isinstance(assisted, bool):
        raise ValueError("invalid_review_summary")
    model_count = visas.get("model", 0)
    if type(model_count) is not int or model_count < 0:
        raise ValueError("invalid_review_summary")
    if "model-silver-shadow" in tiers or assisted or model_count > 0:
        return "model-silver-shadow"
    # Holdout evidence can restrict use, but cannot confer human approval on the fit.
    if not fit - {"synthetic-shadow"}:
        return "synthetic-shadow"
    if "reviewed-shadow" in tiers:
        return "reviewed-shadow"
    return "human-gold-reviewed"
