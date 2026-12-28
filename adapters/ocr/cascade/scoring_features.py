"""Feature extraction, hard veto, stratum inference, and cold-start survival for confidence scoring."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from typing import Any

from adapters.ocr.cascade.post_calibration import clamp01 as _clamp01
from adapters.ocr.cascade.post_calibration import logit as _logit

TRAILING_SEP = re.compile(r"[+−-]?[0-9][0-9 .,]*[.,]")
DECIMAL_DOT_AMBIG = re.compile(r"[+−-]?[0-9]{1,3}\.[0-9]{3}")

META_FEATURE_NAMES: tuple[str, ...] = (
    "word_conf_min",
    "word_conf_mean",
    "word_conf_std",
    "word_count",
    "reading_count",
    "kish_agreement",
    "cross_engine_flag",
    "ocr_disagreement_flag",
    "edit_dispersion",
    "critic_logit",
    "critic_prob",
    "crop_ink_density",
    "crop_border_ink_ratio",
    "crop_sharpness",
    "crop_chromatic_ratio",
    "balance_status_code",
    "balance_degree",
    "table_schema_hamming_dist",
    "col_width_drift_pct",
    "page_boundary_row_flag",
    "digit_ratio",
    "char_length",
    "has_trailing_sep",
    "has_ambiguous_dot",
    "has_mixed_script",
)

_BALANCE_STATUS_CODE = {
    "unknown": math.nan,
    "mismatch": -1.0,
    "unresolved_conflict": -1.0,
    "rounded": 0.5,
    "rounding_policy_gap": 0.5,
    "exact": 1.0,
    "verified_exact": 1.0,
}
_NAN = math.nan


def _mixed_script(text: str) -> bool:
    from adapters.common.text import detect_mixed_script

    return detect_mixed_script(text)


def _normalized_edit_distance(a: str, b: str) -> float:
    if a == b:
        return 0.0
    if not a or not b:
        return 1.0
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        curr = [i] + [0] * len(b)
        for j, cb in enumerate(b, 1):
            curr[j] = min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + (0 if ca == cb else 1))
        prev = curr
    return prev[-1] / max(len(a), len(b))


def _kish_agreement(texts: Sequence[str]) -> float:
    """Kish effective-sample-adjusted reading agreement discounting redundant identical votes."""
    non_empty = [t for t in texts if t]
    if not non_empty:
        return math.nan
    counts: dict[str, int] = {}
    for t in non_empty:
        counts[t] = counts.get(t, 0) + 1
    n = len(non_empty)
    raw = max(counts.values()) / float(n)
    sum_sq = sum(c * c for c in counts.values())
    n_eff = (n * n) / float(sum_sq) if sum_sq > 0 else float(n)
    return _clamp01(raw * (n_eff / (n_eff + 1.0)))


def infer_cell_stratum(cell: Mapping[str, Any], *, modality: str = "pdf_scan") -> tuple[str, str]:
    """Classify a cell into `(modality, criticality)` for Mondrian stratification."""
    explicit = cell.get("criticality")
    if explicit in ("critical_numeric", "non_critical_text"):
        return (modality, str(explicit))
    for rec in (cell.get("readings") or {}).values():
        if any(ch.isdigit() for ch in str((rec or {}).get("text", "")).strip()):
            return (modality, "critical_numeric")
    return (modality, "non_critical_text")


def apply_hard_veto(
    cell: Mapping[str, Any],
    *,
    arithmetic_status: str | None = None,
) -> tuple[bool, tuple[str, ...]]:
    """Layer 1: non-learnable hard veto forcing immediate escalation (`c = 0.0`)."""
    state = str(cell.get("value_state") or cell.get("state") or "").lower()
    if state in ("gap", "unreadable"):
        return True, (state,)
    if not (cell.get("readings") or {}):
        if state == "empty":
            return False, ()
        return True, ("empty_cell",)
    if arithmetic_status in ("mismatch", "unresolved_conflict"):
        return True, ("arithmetic_mismatch",)
    return False, ()


def extract_cell_features(
    cell: Mapping[str, Any],
    word_confidences: Sequence[float] | None = None,
    *,
    critic_score: float | None = None,
    arithmetic_status: str | None = None,
    balance_degree: float | None = None,
    visual_features: Mapping[str, float] | None = None,
    drift_features: Mapping[str, float] | None = None,
) -> dict[str, float]:
    """Extract the 25 domain-neutral NaN-native features for the Layer-2 meta-scorer."""
    readings = cell.get("readings") or {}
    texts = [str((r or {}).get("text", "")).strip() for r in readings.values() if (r or {}).get("text") is not None]
    non_empty = [t for t in texts if t]
    joined = non_empty[0] if non_empty else ""
    if word_confidences:
        norm = [_clamp01(c / 100.0 if c > 1.0 else c) for c in word_confidences]
        w_min, w_mean = min(norm), sum(norm) / len(norm)
        w_std = math.sqrt(sum((x - w_mean) ** 2 for x in norm) / len(norm))
        w_count = float(len(norm))
    else:
        w_min = w_mean = w_std = _NAN
        w_count = 0.0
    distinct = list(dict.fromkeys(non_empty))
    if len(distinct) >= 2:
        dists = [
            _normalized_edit_distance(distinct[i], distinct[j])
            for i in range(len(distinct))
            for j in range(i + 1, len(distinct))
        ]
        disp = sum(dists) / len(dists)
    else:
        disp = 0.0 if distinct else _NAN
    resolution = cell.get("resolution") if isinstance(cell.get("resolution"), Mapping) else None
    resolved_conflict = bool(resolution and resolution.get("resolved_conflict"))
    conflict = False if resolved_conflict else (bool(cell.get("conflict")) or len(distinct) > 1)
    vis, dft = visual_features or {}, drift_features or {}
    c_prob = _clamp01(critic_score) if critic_score is not None else _NAN
    c_logit = _logit(c_prob) if critic_score is not None else _NAN
    return {
        "word_conf_min": w_min,
        "word_conf_mean": w_mean,
        "word_conf_std": w_std,
        "word_count": w_count,
        "reading_count": float(len(readings)),
        "kish_agreement": _kish_agreement(non_empty),
        "cross_engine_flag": 1.0 if cell.get("cross_engine") else 0.0,
        "ocr_disagreement_flag": 1.0 if conflict else 0.0,
        "edit_dispersion": disp,
        "critic_logit": c_logit,
        "critic_prob": c_prob,
        "crop_ink_density": float(vis.get("ink_density", _NAN)),
        "crop_border_ink_ratio": float(vis.get("border_ink_ratio", _NAN)),
        "crop_sharpness": float(vis.get("sharpness_proxy", _NAN)),
        "crop_chromatic_ratio": float(vis.get("chromatic_ratio", _NAN)),
        "balance_status_code": _BALANCE_STATUS_CODE.get(str(arithmetic_status or "unknown"), _NAN),
        "balance_degree": float(balance_degree)
        if (balance_degree is not None and math.isfinite(balance_degree))
        else _NAN,
        "table_schema_hamming_dist": float(dft.get("table_schema_hamming_dist", _NAN)),
        "col_width_drift_pct": float(dft.get("col_width_drift_pct", _NAN)),
        "page_boundary_row_flag": float(dft.get("page_boundary_row_flag", _NAN)),
        "digit_ratio": (sum(1 for ch in joined if ch.isdigit()) / len(joined)) if joined else 0.0,
        "char_length": float(len(joined)),
        "has_trailing_sep": 1.0 if any(TRAILING_SEP.fullmatch(t) for t in non_empty) else 0.0,
        "has_ambiguous_dot": 1.0 if any(DECIMAL_DOT_AMBIG.fullmatch(t) for t in non_empty) else 0.0,
        "has_mixed_script": 1.0 if any(_mixed_script(t) for t in non_empty) else 0.0,
    }


def _cold_start_probability(features: Mapping[str, float], *, critic_score: float | None) -> float:
    """Heuristic-free weakest-link survival probability used before meta-scorer training."""
    w_min = features["word_conf_min"]
    base = w_min if math.isfinite(w_min) else (0.5 if features["reading_count"] >= 2 else 0.48)
    survival = 1.0
    if features["ocr_disagreement_flag"] > 0.5:
        survival *= 0.5
    if features["has_trailing_sep"] > 0.5:
        survival *= 0.3
    elif features["has_ambiguous_dot"] > 0.5:
        survival *= 0.5
    if features["has_mixed_script"] > 0.5:
        survival *= 0.5
    prob = base * survival
    if critic_score is not None:
        prob = min(prob, _clamp01(critic_score))
    return _clamp01(prob)
