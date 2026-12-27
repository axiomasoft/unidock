"""Trainable lightweight linear classifiers for estimates (D12/D15).

Zero hardcoded regexes: uses promoted `LinearMultiClassHead` (O(1) lazy averaged perceptron)
and strictly guards every training call with `guard_domain_training_cohort`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from adapters.extensions.base import guard_domain_training_cohort
from adapters.extensions.lexers import tokenize_unigrams_bigrams as tokenize_text
from adapters.extensions.linear_head import LinearMultiClassHead

__all__ = ["LinearMultiClassHead", "tokenize_text", "train_estimate_classifiers"]

_COL_CLASSES = ("pos", "code", "name", "unit", "qty", "price", "total")
_ROW_CLASSES = ("section_header", "subsection_header", "item", "subtotal", "summary_row")
_TOTAL_CLASSES = (
    "direct_costs",
    "labor",
    "machinist_salary",
    "materials",
    "machines",
    "equipment",
    "overhead",
    "profit",
    "limited",
    "contingency_reserve",
    "subtotal_no_vat",
    "input_vat_compensation",
    "subtotal_with_compensation",
    "vat",
    "grand_total",
    "returnable_informational",
    "additional",
    "other",
)


def _collect_samples(
    examples: Sequence[Mapping[str, Any]],
) -> tuple[
    list[tuple[str, dict[str, float], str]],
    list[tuple[str, dict[str, float], str]],
    list[tuple[str, dict[str, float], str]],
]:
    col_samples: list[tuple[str, dict[str, float], str]] = []
    row_samples: list[tuple[str, dict[str, float], str]] = []
    total_samples: list[tuple[str, dict[str, float], str]] = []

    for ex in examples:
        for item in ex.get("column_examples", ()):
            feats: dict[str, float] = {}
            col_type = item.get("col_type")
            if col_type:
                feats[f"col_type:{col_type}"] = 1.0
            col_samples.append((str(item["text"]), feats, str(item["label"])))
        for item in ex.get("row_examples", ()):
            feats = {str(k): float(v) for k, v in (item.get("features") or {}).items()}
            row_samples.append((str(item["text"]), feats, str(item["label"])))
        for item in ex.get("total_examples", ()):
            feats = {"has_rate": 1.0 if item.get("has_rate") else 0.0}
            total_samples.append((str(item["text"]), feats, str(item["label"])))

    return col_samples, row_samples, total_samples


def train_estimate_classifiers(
    existing_weights: Mapping[str, Any] | None,
    examples: Sequence[Mapping[str, Any]],
    *,
    epochs: int = 8,
    lr: float = 0.25,
) -> dict[str, Any]:
    """Trains the three estimate classifiers strictly after D15 cohort guard verification."""
    guard_domain_training_cohort(examples)
    base = existing_weights or {}

    col_head = LinearMultiClassHead.from_dict(base.get("column_role_classifier", {"classes": _COL_CLASSES}))
    row_head = LinearMultiClassHead.from_dict(base.get("row_type_classifier", {"classes": _ROW_CLASSES}))
    total_head = LinearMultiClassHead.from_dict(base.get("total_kind_classifier", {"classes": _TOTAL_CLASSES}))

    col_samples, row_samples, total_samples = _collect_samples(examples)
    if col_samples:
        col_head.fit(col_samples, epochs=epochs, lr=lr)
    if row_samples:
        row_head.fit(row_samples, epochs=epochs, lr=lr)
    if total_samples:
        total_head.fit(total_samples, epochs=epochs, lr=lr)

    return {
        "column_role_classifier": col_head.to_dict(),
        "row_type_classifier": row_head.to_dict(),
        "total_kind_classifier": total_head.to_dict(),
    }
