"""Gold-only snapshot loaders and D15 family-cohort isolation guards for training/eval."""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

from tools.eval.snapshots import (
    ModelVisaPolicy,
    filter_approved_gold,
    filter_model_verified_silver,
    load_archive,
    reserved_families,
    validate_family_splits,
)
from tools.learning.readiness import TIER_MINIMUMS, compute_kish_deff

ROOT = Path(__file__).resolve().parents[2]
FIXED_FALLBACK_OCR = "tesseract-best"


def load_approved_gold_for_eval(
    snapshots_dir: Path,
    *,
    recursive: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Load strictly human-approved `gold_verified` snapshots for formal evaluation."""
    all_snaps = load_archive(Path(snapshots_dir), recursive=recursive)
    splits = validate_family_splits(all_snaps)
    approved = filter_approved_gold(all_snaps)
    status_counts = Counter(str(s.get("status") or "silver") for s in all_snaps)
    stats = {
        "total_snapshots": len(all_snaps),
        "gold_approved": len(approved),
        "silver": status_counts["silver"],
        "disputed": status_counts["disputed"],
        "splits": splits,
        "cohort_isolation_ok": True,
        "eligible_for_formal_eval": len(approved) > 0,
    }
    return approved, stats


def load_approved_gold_for_training(
    train_snapshots_dir: Path,
    *,
    validation_snapshots_dir: Path | None = ROOT / "corpus/snapshots",
    recursive: bool = True,
    allow_model_verified_silver: bool = False,
    model_visa_policy: ModelVisaPolicy | None = None,
) -> list[dict[str, Any]]:
    """Return approved snapshots eligible for model training (strictly D15-isolated).

    By default only human-approved `gold_verified` snapshots pass. When
    `allow_model_verified_silver=True`, silver snapshots bearing a valid model
    `verification_visa` matching `model_visa_policy` are also accepted for the
    development `train` cohort only (never for validation/eval/holdout).
    """
    candidates = load_archive(Path(train_snapshots_dir), recursive=recursive)
    validate_family_splits(candidates)
    approved_by_id = {str(s["snapshot_id"]): s for s in filter_approved_gold(candidates)}
    if allow_model_verified_silver:
        for snap in filter_model_verified_silver(candidates, policy=model_visa_policy):
            approved_by_id.setdefault(str(snap["snapshot_id"]), snap)
    approved = list(approved_by_id.values())

    if len(approved) != len(candidates):
        unapproved = sorted(
            str(s["snapshot_id"])
            for s in candidates
            if str(s["snapshot_id"]) not in approved_by_id
        )
        raise ValueError(f"unapproved_snapshots_forbidden_in_training:{unapproved[:10]}")

    for snap in approved:
        if snap.get("cohort") != "train":
            raise ValueError(
                f"non_train_cohort_forbidden_in_training:{snap['snapshot_id']}:{snap.get('cohort')}"
            )

    if validation_snapshots_dir is not None and Path(validation_snapshots_dir).is_dir():
        val_snaps = load_archive(Path(validation_snapshots_dir), recursive=True)
        blocked = reserved_families(val_snaps)
        leaked = sorted(
            str(s["family_id"]) for s in approved if str(s["family_id"]) in blocked
        )
        if leaked:
            raise ValueError(f"validation_family_leak_in_training:{leaked[:10]}")

    return approved


def _collect_training_cohorts(
    train_snapshots_dir: Path | None,
    blocked: frozenset[str],
    model_visa_policy: ModelVisaPolicy | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if train_snapshots_dir is None or not Path(train_snapshots_dir).is_dir():
        return [], []
    raw_train = load_archive(Path(train_snapshots_dir), recursive=True)
    train_gold = [
        snap
        for snap in filter_approved_gold(raw_train)
        if snap.get("cohort") == "train" and str(snap["family_id"]) not in blocked
    ]
    gold_ids = {str(s["snapshot_id"]) for s in train_gold}
    train_model_silver = [
        snap
        for snap in filter_model_verified_silver(raw_train, policy=model_visa_policy)
        if str(snap["snapshot_id"]) not in gold_ids
        and snap.get("cohort") == "train"
        and str(snap["family_id"]) not in blocked
    ]
    return train_gold, train_model_silver


def evaluate_gold_training_readiness(
    validation_snapshots_dir: Path = ROOT / "corpus/snapshots",
    *,
    train_snapshots_dir: Path | None = None,
    synthetic_count: int = 0,
    synthetic_dir: Path | None = None,
    allow_model_verified_silver: bool = False,
    model_visa_policy: ModelVisaPolicy | None = None,
) -> dict[str, Any]:
    """Summarize D15 Readiness Gate for MultiTaskCellCriticV2 and PP-OCRv6 LoRA."""
    val_snaps = load_archive(Path(validation_snapshots_dir), recursive=True)
    val_splits = validate_family_splits(val_snaps)
    val_approved = filter_approved_gold(val_snaps)
    status_counts = Counter(str(s.get("status") or "silver") for s in val_snaps)

    eff_synthetic = int(synthetic_count)
    synthetic_info: dict[str, Any] | None = None
    if synthetic_dir is not None:
        from tools.learning.dev_cohort import verify_synthetic_dir

        dir_count, synthetic_info = verify_synthetic_dir(Path(synthetic_dir))
        eff_synthetic = max(eff_synthetic, dir_count)

    train_gold, train_model_silver = _collect_training_cohorts(
        train_snapshots_dir,
        reserved_families(val_snaps),
        model_visa_policy,
    )
    eligible_for_gate = [*train_gold, *train_model_silver] if allow_model_verified_silver else train_gold
    kish = compute_kish_deff(Counter(str(s["family_id"]) for s in eligible_for_gate))

    branches: list[dict[str, Any]] = []
    for branch_id, model_name, contour in (
        ("critic_v2", "MultiTaskCellCriticV2", "Contour A (CPU)"),
        ("l1_lora", "PP-OCRv6 LoRA", "Contour B (GPU)"),
    ):
        spec = TIER_MINIMUMS[branch_id]
        reasons: list[str] = []
        if kish.n_capped < spec["min_real"]:
            reasons.append(f"insufficient_real_rows:{kish.n_capped}<{spec['min_real']}")
        if kish.num_families < spec["min_families"]:
            reasons.append(f"insufficient_families:{kish.num_families}<{spec['min_families']}")
        if eff_synthetic < spec["min_synthetic"]:
            reasons.append(f"insufficient_synthetic_rows:{eff_synthetic}<{spec['min_synthetic']}")
        if kish.n_eff < float(spec["min_n_eff"]):
            reasons.append(f"insufficient_n_eff:{kish.n_eff:.2f}<{float(spec['min_n_eff']):.2f}")
        branches.append(
            {
                "branch": branch_id,
                "model_name": model_name,
                "contour": contour,
                "ready": not reasons,
                "min_real_rows": spec["min_real"],
                "min_families": spec["min_families"],
                "min_synthetic_rows": spec["min_synthetic"],
                "current_real_rows": kish.n_capped,
                "current_families": kish.num_families,
                "n_eff": kish.n_eff,
                "reasons": reasons,
            }
        )

    out: dict[str, Any] = {
        "schema": "gold-training-readiness/1",
        "fixed_fallback_ocr": FIXED_FALLBACK_OCR,
        "allow_model_verified_silver": bool(allow_model_verified_silver),
        "validation_archive": {
            "total_snapshots": len(val_snaps),
            "gold_verified": len(val_approved),
            "silver": status_counts["silver"],
            "disputed": status_counts["disputed"],
            "splits": val_splits,
            "unique_families": len({str(s["family_id"]) for s in val_snaps}),
        },
        "training_eligible_gold": len(train_gold),
        "training_eligible_model_silver": len(train_model_silver),
        "training_visa_breakdown": {"human": len(train_gold), "model": len(train_model_silver)},
        "training_unique_families": kish.num_families,
        "training_n_eff": kish.n_eff,
        "synthetic_count": eff_synthetic,
        "cohort_isolation_ok": True,
        "branches": branches,
    }
    if synthetic_info is not None:
        out["synthetic_dir"] = synthetic_info
    return out
