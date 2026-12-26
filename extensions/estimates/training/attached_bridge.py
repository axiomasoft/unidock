"""Bridge converting attached v2/v3 gold estimates into D15-guarded training examples."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.extensions.base import DomainModelArtifact, guard_domain_training_cohort
from extensions.estimates.contracts.wire_v3 import hydrate_compact_v3
from extensions.estimates.training.classifiers import LinearMultiClassHead, train_estimate_classifiers
from extensions.estimates.training.weights import save_classifier_weights

_DEFAULT_MODEL_PATH = Path(__file__).resolve().parents[1] / "model.json"


def _row_features(row: Mapping[str, Any]) -> dict[str, float]:
    has_qty = row.get("quantity") is not None
    has_price = row.get("unit_price_curr") is not None or row.get("unit_price_base") is not None
    has_total = row.get("total_price_curr") is not None or row.get("total_price_base") is not None
    total_str = str(row.get("total_price_curr") or "")
    return {
        "has_qty": 1.0 if has_qty else 0.0,
        "has_price": 1.0 if has_price else 0.0,
        "has_total": 1.0 if has_total else 0.0,
        "has_code": 1.0 if row.get("code") else 0.0,
        "is_negative": 1.0 if total_str.startswith("-") else 0.0,
        "text_only": 1.0 if (bool(row.get("name")) and not (has_qty or has_price or has_total)) else 0.0,
    }


def attached_v2_to_training_example(
    payload: Mapping[str, Any],
    *,
    family_id: str,
    cohort: str,
    doc_id: str,
) -> dict[str, Any]:
    """Convert canonical v2 or compact v3 estimate payload into a training example record."""
    hydrated = hydrate_compact_v3(payload) if "e" in payload else dict(payload)
    row_examples: list[dict[str, Any]] = []
    total_examples: list[dict[str, Any]] = []
    column_examples: list[dict[str, Any]] = []

    for est in hydrated.get("estimates") or ():
        for row in est.get("rows") or ():
            name = str(row.get("name") or "").strip()
            rtype = str(row.get("row_type") or "")
            if not name or not rtype:
                continue
            row_examples.append({"text": name, "label": rtype, "features": _row_features(row)})
        for tot in est.get("totals") or ():
            label = str(tot.get("label") or "").strip()
            kind = str(tot.get("kind") or "").strip()
            if not label or not kind:
                continue
            total_examples.append({"text": label, "label": kind, "has_rate": tot.get("rate") is not None})
        for col in est.get("columns") or ():
            hdr = str(col.get("header_text") or "").strip()
            role = str(col.get("role") or "").strip()
            if hdr and role:
                column_examples.append({"text": hdr, "label": role, "col_type": col.get("value_type")})

    return {
        "doc_id": doc_id,
        "family_id": family_id,
        "cohort": cohort,
        "column_examples": column_examples,
        "row_examples": row_examples,
        "total_examples": total_examples,
    }


def _evaluate_head(
    head: LinearMultiClassHead,
    samples: Sequence[tuple[str, dict[str, float], str]],
) -> dict[str, Any]:
    if not samples:
        return {"count": 0, "accuracy": 0.0, "macro_f1": 0.0}
    correct = 0
    tp: Counter[str] = Counter()
    fp: Counter[str] = Counter()
    fn: Counter[str] = Counter()
    labels: set[str] = set()
    for text, feats, gold in samples:
        labels.add(gold)
        pred, _ = head.predict(text, feats)
        if pred == gold:
            correct += 1
            tp[gold] += 1
        else:
            fn[gold] += 1
            if pred is not None:
                fp[pred] += 1
                labels.add(pred)
    f1s: list[float] = []
    for lbl in sorted(labels):
        denom = 2 * tp[lbl] + fp[lbl] + fn[lbl]
        f1s.append((2 * tp[lbl] / denom) if denom > 0 else 0.0)
    return {
        "count": len(samples),
        "accuracy": round(correct / len(samples), 4),
        "macro_f1": round(sum(f1s) / len(f1s), 4) if f1s else 0.0,
    }


def _extract_eval_samples(
    examples: Sequence[Mapping[str, Any]],
) -> tuple[
    list[tuple[str, dict[str, float], str]],
    list[tuple[str, dict[str, float], str]],
    list[tuple[str, dict[str, float], str]],
]:
    col_s: list[tuple[str, dict[str, float], str]] = []
    row_s: list[tuple[str, dict[str, float], str]] = []
    tot_s: list[tuple[str, dict[str, float], str]] = []
    for ex in examples:
        for item in ex.get("column_examples") or ():
            feats = {f"col_type:{item['col_type']}": 1.0} if item.get("col_type") else {}
            col_s.append((str(item["text"]), feats, str(item["label"])))
        for item in ex.get("row_examples") or ():
            feats = {str(k): float(v) for k, v in (item.get("features") or {}).items()}
            row_s.append((str(item["text"]), feats, str(item["label"])))
        for item in ex.get("total_examples") or ():
            tot_s.append((str(item["text"]), {"has_rate": 1.0 if item.get("has_rate") else 0.0}, str(item["label"])))
    return col_s, row_s, tot_s


def train_and_evaluate(
    train_examples: Sequence[Mapping[str, Any]],
    val_examples: Sequence[Mapping[str, Any]],
    *,
    base_model_path: Path | str | None = None,
    weights_dir: Path | str | None = None,
    new_version: str = "2.2.0-trained",
    epochs: int = 8,
    lr: float = 0.25,
) -> dict[str, Any]:
    """Train estimate linear heads with strict D15 holdout and cross-family isolation."""
    guard_domain_training_cohort(train_examples)
    train_fams = {str(ex["family_id"]) for ex in train_examples if ex.get("family_id")}
    val_fams = {str(ex["family_id"]) for ex in val_examples if ex.get("family_id")}
    overlap = train_fams & val_fams
    if overlap:
        raise ValueError(f"domain_family_overlap:{sorted(overlap)}")

    base_model = DomainModelArtifact.from_json_file(base_model_path or _DEFAULT_MODEL_PATH)
    trained_cw = train_estimate_classifiers(
        base_model.weights.get("classifier_weights"),
        train_examples,
        epochs=epochs,
        lr=lr,
    )
    saved_manifest = save_classifier_weights(weights_dir, trained_cw) if weights_dir is not None else None
    col_s, row_s, tot_s = _extract_eval_samples(val_examples)
    return {
        "version": new_version,
        "train_families": sorted(train_fams),
        "val_families": sorted(val_fams),
        "weights_dir": str(weights_dir) if weights_dir is not None else None,
        "weights_manifest": saved_manifest,
        "metrics": {
            "column_role_classifier": _evaluate_head(LinearMultiClassHead.from_dict(trained_cw["column_role_classifier"]), col_s),
            "row_type_classifier": _evaluate_head(LinearMultiClassHead.from_dict(trained_cw["row_type_classifier"]), row_s),
            "total_kind_classifier": _evaluate_head(LinearMultiClassHead.from_dict(trained_cw["total_kind_classifier"]), tot_s),
        },
        "classifier_weights": trained_cw,
    }
