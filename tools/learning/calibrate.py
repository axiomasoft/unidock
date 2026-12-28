"""Contour A (`bwrap`) training & certification: GroupKFold GBDT + Beta/IVAP + Mondrian Cluster-LTT."""

from __future__ import annotations

import hashlib
import json
import sys
from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

from adapters.ocr.cascade.calibration import (
    ALLOWED_CALIBRATION_COHORTS,
    FORBIDDEN_CALIBRATION_COHORTS,
    CalibrationObservation,
    MondrianCalibrator,
)
from adapters.ocr.cascade.post_calibration import BetaCalibrator, InductiveVennAbers
from adapters.ocr.cascade.risk_bounds import to_decimal
from adapters.ocr.cascade.scoring import META_FEATURE_NAMES
from tools.eval.calibration_metrics import (
    adaptive_calibration_error,
    brier_decomposition,
    cluster_family_weights,
    mce_at_tail,
    pre_calibration_power_check,
    smooth_ece,
    weighted_nll,
)
from tools.learning.cohort_guard import guard_training_rows
from tools.learning.gbdt_trainer import train_meta_scorer

BASE = Path("/data")
OUT = Path("/out")
_ZERO_SHA = "0" * 64


def group_kfold_by_family(
    rows: Sequence[Mapping[str, Any]],
    *,
    n_splits: int = 5,
) -> list[tuple[list[int], list[int]]]:
    """Deterministic `GroupKFold(family_id)` guaranteeing zero family overlap between folds."""
    if not rows:
        return []
    fams = sorted({str(r["family_id"]) for r in rows})
    k = max(2, min(n_splits, len(fams))) if len(fams) >= 2 else 1
    if k == 1:
        idx = list(range(len(rows)))
        return [(idx, idx)]
    fam_fold = {fid: i % k for i, fid in enumerate(fams)}
    folds: list[tuple[list[int], list[int]]] = []
    for fold_id in range(k):
        val_idx = [i for i, r in enumerate(rows) if fam_fold[str(r["family_id"])] == fold_id]
        tr_idx = [i for i, r in enumerate(rows) if fam_fold[str(r["family_id"])] != fold_id]
        folds.append((tr_idx, val_idx))
    return folds


def _assert_row_cohorts(
    rows: Sequence[Mapping[str, Any]],
    *,
    evaluation_family_ids: Iterable[str] = (),
    krippendorff_alpha: float | Decimal | None = None,
) -> None:
    guard_training_rows(
        rows,
        allowed_cohorts=frozenset(ALLOWED_CALIBRATION_COHORTS) - frozenset(FORBIDDEN_CALIBRATION_COHORTS),
        reserved_family_ids=evaluation_family_ids,
        require_family_id=True,
        error_prefix="cohort_leak",
        conflict_prefix="family_cohort_overlap",
        reserved_prefix="evaluation_family_overlap",
    )
    if krippendorff_alpha is not None and to_decimal(krippendorff_alpha) < Decimal("0.800"):
        raise ValueError(f"krippendorff_below_0_800:{krippendorff_alpha}")


def _compute_oof_scores(
    rows: Sequence[Mapping[str, Any]],
    feature_rows: Sequence[dict[str, Any]],
    labels: Sequence[int],
    weights: Sequence[float],
    *,
    n_splits: int,
    max_depth: int,
    min_child_samples: int,
    n_estimators: int,
) -> list[float]:
    oof_raw = [0.5] * len(rows)
    for tr_idx, val_idx in group_kfold_by_family(rows, n_splits=n_splits):
        fold_scorer = train_meta_scorer(
            [feature_rows[i] for i in tr_idx],
            [labels[i] for i in tr_idx],
            META_FEATURE_NAMES,
            weights=[weights[i] for i in tr_idx],
            max_depth=max_depth,
            min_child_samples=min_child_samples,
            n_estimators=n_estimators,
        )
        for i in val_idx:
            oof_raw[i] = fold_scorer.predict_proba(feature_rows[i])
    return oof_raw


def _fit_post_calibrator(
    oof_raw: Sequence[float],
    labels: Sequence[int],
    weights: Sequence[float],
    *,
    n_families: int,
) -> tuple[BetaCalibrator | InductiveVennAbers, str]:
    if n_families < 500:
        return BetaCalibrator.fit(oof_raw, labels, weights=weights), "beta"
    return InductiveVennAbers.fit(oof_raw, labels, weights=weights), "ivap"


def _compute_calibration_metrics(
    oof_cal: Sequence[float],
    labels: Sequence[int],
    family_ids: Sequence[str],
    *,
    n_families: int,
    strata_count: int,
) -> dict[str, Any]:
    return {
        "n_rows": len(labels),
        "n_families": n_families,
        "sm_ece": smooth_ece(oof_cal, labels, family_ids=family_ids),
        "ace": adaptive_calibration_error(oof_cal, labels, family_ids=family_ids),
        "mce_tail": mce_at_tail(oof_cal, labels, family_ids=family_ids),
        "brier": brier_decomposition(oof_cal, labels, family_ids=family_ids),
        "nll": weighted_nll(oof_cal, labels, family_ids=family_ids),
        "power_check": pre_calibration_power_check(n_families, strata_count=max(1, strata_count)),
    }


def fit_and_certify_calibrator(
    rows: Sequence[Mapping[str, Any]],
    *,
    evaluation_family_ids: Iterable[str] = (),
    krippendorff_alpha: float | Decimal | None = None,
    alpha_by_criticality: Mapping[str, Decimal | float] | None = None,
    delta: Decimal | float = Decimal("0.05"),
    min_coverage: Decimal | float = Decimal("0.25"),
    method: str = "cluster_ltt_hb",
    n_splits: int = 5,
    max_depth: int = 3,
    min_child_samples: int = 50,
    n_estimators: int = 12,
    pol_version: str = _ZERO_SHA,
    gate_epoch: int = 1,
    verifier_sha: str = _ZERO_SHA,
) -> dict[str, Any]:
    """Train Layer-2 meta-scorer, Layer-3 Beta/IVAP, and Contour-2 Mondrian Cluster-LTT."""
    if not rows:
        raise ValueError("empty_calibration_rows")
    _assert_row_cohorts(rows, evaluation_family_ids=evaluation_family_ids, krippendorff_alpha=krippendorff_alpha)
    feature_rows = [dict(r["features"]) for r in rows]
    labels = [1 if int(r["is_correct"]) else 0 for r in rows]
    family_ids = [str(r["family_id"]) for r in rows]
    unique_fams = sorted(set(family_ids))
    weights = cluster_family_weights(family_ids)

    oof_raw = _compute_oof_scores(
        rows,
        feature_rows,
        labels,
        weights,
        n_splits=n_splits,
        max_depth=max_depth,
        min_child_samples=min_child_samples,
        n_estimators=n_estimators,
    )
    post_cal, cal_kind = _fit_post_calibrator(oof_raw, labels, weights, n_families=len(unique_fams))
    oof_cal = [post_cal.predict(s) for s in oof_raw]
    final_scorer = train_meta_scorer(
        feature_rows,
        labels,
        META_FEATURE_NAMES,
        weights=weights,
        max_depth=max_depth,
        min_child_samples=min_child_samples,
        n_estimators=n_estimators,
    )
    obs = [
        CalibrationObservation(
            family_id=str(r["family_id"]),
            score=oof_cal[i],
            loss=to_decimal(r.get("loss", Decimal("0.00") if labels[i] else Decimal("1.00"))),
            modality=str(r.get("modality", "pdf_scan")),
            criticality=str(r.get("criticality", "critical_numeric")),
            cohort=str(r.get("cohort", "development")),
        )
        for i, r in enumerate(rows)
    ]
    mondrian = MondrianCalibrator.fit(
        obs,
        alpha_by_criticality=alpha_by_criticality,
        delta=delta,
        min_coverage=min_coverage,
        method=method,
        evaluation_family_ids=evaluation_family_ids,
        krippendorff_alpha=krippendorff_alpha,
        pol_version=pol_version,
        gate_epoch=gate_epoch,
        verifier_sha=verifier_sha,
        model_sha=final_scorer.model_sha,
        calibrator_kind=cal_kind,
    )
    cert_dicts = [c.to_dict() for c in mondrian.certificates.values()]
    metrics = _compute_calibration_metrics(
        oof_cal, labels, family_ids, n_families=len(unique_fams), strata_count=len(cert_dicts)
    )
    return {
        "schema": "confidence-calibration-bundle/1",
        "model_sha": final_scorer.model_sha,
        "meta_scorer": final_scorer.to_dict(),
        "post_calibrator": post_cal.to_dict(),
        "calibrator_kind": cal_kind,
        "certificates": cert_dicts,
        "metrics": metrics,
    }


def train_confidence_calibrator_contour_a(
    base_dir: Path = BASE,
    out_dir: Path = OUT,
) -> dict[str, Any]:
    """Contour A (`bwrap`) entrypoint reading `/data/manifest.json` and writing weights to `/out`."""
    manifest = json.loads((base_dir / "manifest.json").read_text(encoding="utf-8"))
    if manifest.get("processor") != "confidence-calibration":
        raise ValueError("scope")
    rows = list(manifest.get("rows") or ())
    bundle = fit_and_certify_calibrator(
        rows,
        evaluation_family_ids=manifest.get("evaluation_family_ids") or (),
        krippendorff_alpha=manifest.get("krippendorff_alpha"),
        pol_version=str(manifest.get("pol_version") or _ZERO_SHA),
        gate_epoch=int(manifest.get("gate_epoch", 1)),
        verifier_sha=str(manifest.get("verifier_sha") or _ZERO_SHA),
        max_depth=int(manifest.get("max_depth", 3)),
        min_child_samples=int(manifest.get("min_child_samples", 50)),
        n_estimators=int(manifest.get("n_estimators", 12)),
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    weights_bytes = (json.dumps(bundle["meta_scorer"], sort_keys=True, indent=2) + "\n").encode("utf-8")
    (out_dir / "meta_scorer.json").write_bytes(weights_bytes)
    (out_dir / "post_calibrator.json").write_text(
        json.dumps(bundle["post_calibrator"], sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )
    (out_dir / "certificates.json").write_text(
        json.dumps(bundle["certificates"], sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )
    (out_dir / "metrics.json").write_text(
        json.dumps(bundle["metrics"], sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )
    artifact_sha = hashlib.sha256(weights_bytes).hexdigest()
    (out_dir / "artifact.sha256").write_text(artifact_sha + "\n", encoding="utf-8")
    return {
        "model_sha": bundle["model_sha"],
        "artifact_sha256": artifact_sha,
        "calibrator_kind": bundle["calibrator_kind"],
        "certificates_count": len(bundle["certificates"]),
        "metrics": bundle["metrics"],
    }


if __name__ == "__main__":
    train_confidence_calibrator_contour_a(BASE, OUT)
    sys.exit(0)
