"""Trainable lightweight linear classifiers and dataset exporter for estimates (D12/D15).

Zero hardcoded regexes: uses character-based tokenization (unigrams + bigrams, yo->e) and
strictly guards every training/export call with `guard_domain_training_cohort`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import hashlib
import json
import math
from pathlib import Path
from typing import Any

from adapters.extensions.base import guard_domain_training_cohort


def tokenize_text(text: str) -> tuple[str, ...]:
    """Character-based tokenizer producing normalized unigrams and adjacent bigrams."""
    normalized = (text or "").casefold().replace("ё", "е")
    words: list[str] = []
    buf: list[str] = []
    for ch in normalized:
        if ch.isalnum() or ch in ("%", "№"):
            buf.append(ch)
        else:
            if buf:
                words.append("".join(buf))
                buf.clear()
    if buf:
        words.append("".join(buf))
    tokens = list(words)
    for i in range(len(words) - 1):
        tokens.append(f"{words[i]}_{words[i + 1]}")
    return tuple(tokens)


class LinearMultiClassHead:
    """Serializable multi-class linear head with averaged-perceptron training."""

    def __init__(
        self,
        classes: Sequence[str],
        bias: Mapping[str, float] | None = None,
        tokens: Mapping[str, Mapping[str, float]] | None = None,
        features: Mapping[str, Mapping[str, float]] | None = None,
    ) -> None:
        self.classes = tuple(str(c) for c in classes)
        self.bias: dict[str, float] = {c: float((bias or {}).get(c, 0.0)) for c in self.classes}
        self.tokens: dict[str, dict[str, float]] = {
            c: {str(k): float(v) for k, v in (tokens or {}).get(c, {}).items()} for c in self.classes
        }
        self.features: dict[str, dict[str, float]] = {
            c: {str(k): float(v) for k, v in (features or {}).get(c, {}).items()} for c in self.classes
        }

    def is_trained(self) -> bool:
        return any(self.tokens[c] or self.features[c] for c in self.classes)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "LinearMultiClassHead":
        return cls(
            classes=data.get("classes", ()),
            bias=data.get("bias"),
            tokens=data.get("tokens"),
            features=data.get("features"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "classes": list(self.classes),
            "bias": {k: round(v, 6) for k, v in self.bias.items() if v != 0.0},
            "tokens": {
                c: {k: round(v, 6) for k, v in sorted(vals.items()) if v != 0.0}
                for c, vals in self.tokens.items()
                if any(v != 0.0 for v in vals.values())
            },
            "features": {
                c: {k: round(v, 6) for k, v in sorted(vals.items()) if v != 0.0}
                for c, vals in self.features.items()
                if any(v != 0.0 for v in vals.values())
            },
        }

    def score(self, text: str, struct_features: Mapping[str, float] | None = None) -> dict[str, float]:
        toks = set(tokenize_text(text))
        feats = struct_features or {}
        scores: dict[str, float] = {}
        for c in self.classes:
            s = self.bias.get(c, 0.0)
            tok_w = self.tokens.get(c, {})
            for t in toks:
                if t in tok_w:
                    s += tok_w[t]
            feat_w = self.features.get(c, {})
            for k, v in feats.items():
                if k in feat_w:
                    s += feat_w[k] * float(v)
            scores[c] = s
        return scores

    def predict(
        self,
        text: str,
        struct_features: Mapping[str, float] | None = None,
    ) -> tuple[str | None, float]:
        if not self.classes or not self.is_trained():
            return None, 0.0
        scores = self.score(text, struct_features)
        ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
        best_label, best_score = ranked[0]
        if best_score <= 0.0:
            return None, 0.0
        # Softmax probability calibrated to stay conservative on unseen tokens.
        max_s = best_score
        exps = [math.exp(max(-20.0, min(20.0, s - max_s))) for _, s in ranked]
        denom = sum(exps)
        conf = exps[0] / denom if denom > 0.0 else 0.0
        return best_label, round(conf, 4)

    def fit(
        self,
        samples: Sequence[tuple[str, Mapping[str, float], str]],
        *,
        epochs: int = 8,
        lr: float = 0.25,
    ) -> None:
        """Averaged-perceptron multi-class update over (text, features, label) tuples."""
        if not samples or not self.classes:
            return
        class_set = set(self.classes)
        valid = [(text, dict(feats), label) for text, feats, label in samples if label in class_set]
        if not valid:
            return

        # Pre-tokenize once for deterministic training speed.
        encoded = [(set(tokenize_text(text)), feats, label) for text, feats, label in valid]
        avg_bias: dict[str, float] = {c: 0.0 for c in self.classes}
        avg_tok: dict[str, dict[str, float]] = {c: {} for c in self.classes}
        avg_feat: dict[str, dict[str, float]] = {c: {} for c in self.classes}
        steps = 0

        for _ in range(max(1, epochs)):
            for toks, feats, gold in encoded:
                steps += 1
                scores: dict[str, float] = {}
                for c in self.classes:
                    s = self.bias[c]
                    tw = self.tokens[c]
                    for t in toks:
                        s += tw.get(t, 0.0)
                    fw = self.features[c]
                    for k, v in feats.items():
                        s += fw.get(k, 0.0) * float(v)
                    scores[c] = s
                pred = max(self.classes, key=lambda c: (scores[c], c == gold))
                if pred != gold or scores[gold] <= 0.0:
                    self.bias[gold] += lr
                    for t in toks:
                        self.tokens[gold][t] = self.tokens[gold].get(t, 0.0) + lr
                    for k, v in feats.items():
                        self.features[gold][k] = self.features[gold].get(k, 0.0) + lr * float(v)
                    if pred != gold:
                        self.bias[pred] -= lr
                        for t in toks:
                            self.tokens[pred][t] = self.tokens[pred].get(t, 0.0) - lr
                        for k, v in feats.items():
                            self.features[pred][k] = self.features[pred].get(k, 0.0) - lr * float(v)

                for c in self.classes:
                    avg_bias[c] += self.bias[c]
                    for t, w in self.tokens[c].items():
                        avg_tok[c][t] = avg_tok[c].get(t, 0.0) + w
                    for k, w in self.features[c].items():
                        avg_feat[c][k] = avg_feat[c].get(k, 0.0) + w

        inv = 1.0 / steps
        for c in self.classes:
            self.bias[c] = avg_bias[c] * inv
            self.tokens[c] = {t: w * inv for t, w in avg_tok[c].items() if abs(w * inv) > 1e-6}
            self.features[c] = {k: w * inv for k, w in avg_feat[c].items() if abs(w * inv) > 1e-6}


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

    col_head = LinearMultiClassHead.from_dict(
        base.get("column_role_classifier", {"classes": ("pos", "code", "name", "unit", "qty", "price", "total")})
    )
    row_head = LinearMultiClassHead.from_dict(
        base.get(
            "row_type_classifier",
            {"classes": ("section_header", "subsection_header", "item", "subtotal", "summary_row")},
        )
    )
    total_head = LinearMultiClassHead.from_dict(
        base.get(
            "total_kind_classifier",
            {
                "classes": (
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
            },
        )
    )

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


def export_training_dataset(
    examples: Sequence[Mapping[str, Any]],
    output_dir: Path | str,
) -> dict[str, Any]:
    """Exports guarded JSONL training splits and a SHA-256 manifest for external model training."""
    guard_domain_training_cohort(examples)
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)

    splits: dict[str, list[dict[str, Any]]] = {"columns": [], "rows": [], "totals": []}
    for ex in examples:
        family_id = str(ex["family_id"])
        cohort = str(ex["cohort"])
        for item in ex.get("column_examples", ()):
            splits["columns"].append({"family_id": family_id, "cohort": cohort, **dict(item)})
        for item in ex.get("row_examples", ()):
            splits["rows"].append({"family_id": family_id, "cohort": cohort, **dict(item)})
        for item in ex.get("total_examples", ()):
            splits["totals"].append({"family_id": family_id, "cohort": cohort, **dict(item)})

    files_meta: dict[str, dict[str, Any]] = {}
    for name, records in splits.items():
        path = out / f"{name}.jsonl"
        payload = "".join(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n" for rec in records)
        data = payload.encode("utf-8")
        path.write_bytes(data)
        files_meta[path.name] = {
            "count": len(records),
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }

    manifest = {
        "module_family": "estimates_domain",
        "schema": "estimates-training-dataset/1",
        "families": sorted({str(ex["family_id"]) for ex in examples}),
        "files": files_meta,
    }
    manifest_path = out / "dataset_manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return manifest
