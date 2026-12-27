"""Domain-neutral linear multi-class head (O(1) lazy averaged perceptron), evaluator, and JSONL exporter."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
from typing import Any

from adapters.extensions.base import guard_domain_training_cohort
from adapters.extensions.lexers import tokenize_unigrams_bigrams

SampleTuple = tuple[str, Mapping[str, float], str]


class LinearMultiClassHead:
    """Serializable multi-class linear head with O(1) lazy averaged-perceptron training."""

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

    def _score_encoded(self, toks: set[str], feats: Mapping[str, float]) -> dict[str, float]:
        scores: dict[str, float] = {}
        for cls_name in self.classes:
            total = self.bias.get(cls_name, 0.0)
            tok_w = self.tokens.get(cls_name, {})
            for tok in toks:
                if tok in tok_w:
                    total += tok_w[tok]
            feat_w = self.features.get(cls_name, {})
            for key, val in feats.items():
                if key in feat_w:
                    total += feat_w[key] * float(val)
            scores[cls_name] = total
        return scores

    def score(self, text: str, struct_features: Mapping[str, float] | None = None) -> dict[str, float]:
        return self._score_encoded(set(tokenize_unigrams_bigrams(text)), struct_features or {})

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
        exps = [math.exp(max(-20.0, min(20.0, s - best_score))) for _, s in ranked]
        denom = sum(exps)
        conf = exps[0] / denom if denom > 0.0 else 0.0
        return best_label, round(conf, 4)

    def _apply_lazy_update(
        self,
        cls_name: str,
        delta: float,
        step_weight: float,
        toks: set[str],
        feats: Mapping[str, float],
        cached_bias: dict[str, float],
        cached_tok: dict[str, dict[str, float]],
        cached_feat: dict[str, dict[str, float]],
    ) -> None:
        self.bias[cls_name] += delta
        cached_bias[cls_name] += step_weight * delta
        tw = self.tokens[cls_name]
        ctw = cached_tok[cls_name]
        for tok in toks:
            tw[tok] = tw.get(tok, 0.0) + delta
            ctw[tok] = ctw.get(tok, 0.0) + step_weight * delta
        fw = self.features[cls_name]
        cfw = cached_feat[cls_name]
        for key, val in feats.items():
            f_delta = delta * val
            fw[key] = fw.get(key, 0.0) + f_delta
            cfw[key] = cfw.get(key, 0.0) + step_weight * f_delta

    def fit(
        self,
        samples: Sequence[SampleTuple],
        *,
        epochs: int = 8,
        lr: float = 0.25,
    ) -> None:
        """O(1) lazy averaged-perceptron multi-class update over `(text, features, label)`.

        Maintains exact mathematical equivalence to averaging every step:
        `w_avg = w_final - (1 / T) * sum((t - 1) * delta_t)` while only touching active
        tokens/features on mistake steps (`O(|x|)` instead of `O(|C| * |V|)`).
        """
        if not samples or not self.classes:
            return
        class_set = set(self.classes)
        encoded = [
            (set(tokenize_unigrams_bigrams(text)), {k: float(v) for k, v in feats.items()}, label)
            for text, feats, label in samples
            if label in class_set
        ]
        if not encoded:
            return

        cached_bias: dict[str, float] = {c: 0.0 for c in self.classes}
        cached_tok: dict[str, dict[str, float]] = {c: {} for c in self.classes}
        cached_feat: dict[str, dict[str, float]] = {c: {} for c in self.classes}
        steps = 0

        for _ in range(max(1, epochs)):
            for toks, feats, gold in encoded:
                steps += 1
                scores = self._score_encoded(toks, feats)
                pred = max(self.classes, key=lambda c: (scores[c], c == gold))
                if pred != gold or scores[gold] <= 0.0:
                    step_w = float(steps - 1)
                    self._apply_lazy_update(gold, lr, step_w, toks, feats, cached_bias, cached_tok, cached_feat)
                    if pred != gold:
                        self._apply_lazy_update(pred, -lr, step_w, toks, feats, cached_bias, cached_tok, cached_feat)

        inv = 1.0 / steps
        for cls_name in self.classes:
            self.bias[cls_name] = self.bias[cls_name] - cached_bias[cls_name] * inv
            self.tokens[cls_name] = {
                tok: avg
                for tok, w in self.tokens[cls_name].items()
                if abs(avg := (w - cached_tok[cls_name].get(tok, 0.0) * inv)) > 1e-6
            }
            self.features[cls_name] = {
                key: avg
                for key, w in self.features[cls_name].items()
                if abs(avg := (w - cached_feat[cls_name].get(key, 0.0) * inv)) > 1e-6
            }


def evaluate_linear_head(
    head: LinearMultiClassHead,
    samples: Sequence[SampleTuple],
) -> dict[str, Any]:
    """Computes exact accuracy and macro-F1 over `(text, features, gold_label)` tuples."""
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
    f1s = [
        (2 * tp[lbl] / denom) if (denom := 2 * tp[lbl] + fp[lbl] + fn[lbl]) > 0 else 0.0
        for lbl in sorted(labels)
    ]
    return {
        "count": len(samples),
        "accuracy": round(correct / len(samples), 4),
        "macro_f1": round(sum(f1s) / len(f1s), 4) if f1s else 0.0,
    }


def export_guarded_jsonl_dataset(
    examples: Sequence[Mapping[str, Any]],
    output_dir: Path | str,
    *,
    module_family: str,
    dataset_schema: str,
    split_extractors: Mapping[str, Callable[[Mapping[str, Any]], Sequence[Mapping[str, Any]]]],
    reserved_families: frozenset[str] | set[str] | Sequence[str] = frozenset(),
) -> dict[str, Any]:
    """Exports D15-guarded JSONL training splits atomically with a SHA-256 manifest."""
    guard_domain_training_cohort(examples, reserved_families=reserved_families)
    out = Path(output_dir)
    if out.exists():
        raise FileExistsError(f"dataset output directory already exists: {out}")

    splits: dict[str, list[dict[str, Any]]] = {name: [] for name in split_extractors}
    for ex in examples:
        family_id = str(ex["family_id"])
        cohort = str(ex["cohort"])
        for split_name, extractor in split_extractors.items():
            for item in extractor(ex):
                splits[split_name].append({"family_id": family_id, "cohort": cohort, **dict(item)})

    for records in splits.values():
        records.sort(key=lambda rec: (rec["family_id"], json.dumps(rec, ensure_ascii=False, sort_keys=True)))

    out.parent.mkdir(parents=True, exist_ok=True)
    partial = out.with_name(f"{out.name}.partial")
    if partial.exists():
        shutil.rmtree(partial)
    partial.mkdir(mode=0o700)
    try:
        files_meta: dict[str, dict[str, Any]] = {}
        for name, records in splits.items():
            path = partial / f"{name}.jsonl"
            payload = "".join(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n" for rec in records)
            data = payload.encode("utf-8")
            path.write_bytes(data)
            files_meta[path.name] = {
                "count": len(records),
                "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        manifest = {
            "schema_version": 1,
            "module_family": module_family,
            "schema": dataset_schema,
            "families": sorted({str(ex["family_id"]) for ex in examples}),
            "files": files_meta,
        }
        (partial / "dataset_manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        os.replace(partial, out)
    except BaseException:
        if partial.exists():
            shutil.rmtree(partial)
        raise
    return manifest
