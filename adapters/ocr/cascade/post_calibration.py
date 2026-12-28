"""Layer 2 tree meta-scorer evaluator (`lightgbm_trees/1`) and Layer 3 Beta / IVAP calibrators."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

_NAN = math.nan


def clamp01(value: float) -> float:
    if isinstance(value, bool) or not math.isfinite(value):
        return 0.0
    return max(0.0, min(1.0, float(value)))


def sigmoid(z: float) -> float:
    if z >= 35.0:
        return 1.0
    if z <= -35.0:
        return 0.0
    return 1.0 / (1.0 + math.exp(-z))


def logit(p: float, eps: float = 1e-6) -> float:
    q = max(eps, min(1.0 - eps, clamp01(p)))
    return math.log(q / (1.0 - q))


def eval_tree(node: Mapping[str, Any], features: Mapping[str, float]) -> float:
    if "leaf_value" in node:
        return float(node["leaf_value"])
    name = str(node["feature_name"])
    val = features.get(name, _NAN)
    if val is None or not math.isfinite(val):
        branch = node["left_child"] if node.get("default_left", True) else node["right_child"]
    elif val <= float(node["threshold"]):
        branch = node["left_child"]
    else:
        branch = node["right_child"]
    return eval_tree(branch, features)


@dataclass(frozen=True)
class TreeEnsembleMetaScorer:
    """Layer 2 evaluator for external `lightgbm_trees/1` weights (zero weights in adapters/)."""

    model_sha: str
    backend: str
    feature_names: tuple[str, ...]
    init_score: float
    trees: tuple[dict[str, Any], ...]

    def predict_logit(self, features: Mapping[str, float]) -> float:
        total = self.init_score
        for tree in self.trees:
            total += eval_tree(tree, features)
        return total

    def predict_proba(self, features: Mapping[str, float]) -> float:
        return clamp01(sigmoid(self.predict_logit(features)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "lightgbm_trees/1",
            "model_sha": self.model_sha,
            "backend": self.backend,
            "feature_names": list(self.feature_names),
            "init_score": self.init_score,
            "trees": list(self.trees),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TreeEnsembleMetaScorer:
        if data.get("schema") != "lightgbm_trees/1":
            raise ValueError("unsupported_meta_scorer_schema")
        raw_trees = list(data.get("trees") or ())
        payload = json.dumps(
            {
                "feature_names": list(data["feature_names"]),
                "init_score": float(data.get("init_score", 0.0)),
                "trees": raw_trees,
            },
            sort_keys=True,
        ).encode("utf-8")
        digest = str(data.get("model_sha") or hashlib.sha256(payload).hexdigest())
        return cls(
            model_sha=digest,
            backend=str(data.get("backend", "pure_python_gbdt")),
            feature_names=tuple(str(n) for n in data["feature_names"]),
            init_score=float(data.get("init_score", 0.0)),
            trees=tuple(raw_trees),
        )


@dataclass(frozen=True)
class BetaCalibrator:
    """Layer 3 Beta calibration (`a >= 0, b >= 0`) for `< 500` development families."""

    a: float
    b: float
    c: float

    def predict(self, score: float) -> float:
        s = max(1e-6, min(1.0 - 1e-6, clamp01(score)))
        return clamp01(sigmoid(self.a * math.log(s) - self.b * math.log(1.0 - s) + self.c))

    @classmethod
    def fit(
        cls,
        scores: Sequence[float],
        labels: Sequence[int],
        *,
        weights: Sequence[float] | None = None,
        epochs: int = 120,
        lr: float = 0.25,
        l2: float = 1e-3,
    ) -> BetaCalibrator:
        if not scores or len(scores) != len(labels):
            return cls(1.0, 1.0, 0.0)
        n = len(scores)
        ws = [float(w) for w in weights] if weights is not None else [1.0 / n] * n
        w_sum = sum(ws) or 1.0
        ws = [w / w_sum for w in ws]
        xs = [max(1e-6, min(1.0 - 1e-6, clamp01(s))) for s in scores]
        ys = [1.0 if int(y) else 0.0 for y in labels]
        a, b, c = 1.0, 1.0, 0.0
        for _ in range(max(1, epochs)):
            ga = gb = gc = 0.0
            for x, y, w in zip(xs, ys, ws, strict=False):
                lx = math.log(x)
                l1x = -math.log(1.0 - x)
                err = (sigmoid(a * lx + b * l1x + c) - y) * w
                ga += err * lx
                gb += err * l1x
                gc += err
            a = max(0.0, a - lr * (ga + l2 * (a - 1.0)))
            b = max(0.0, b - lr * (gb + l2 * (b - 1.0)))
            c -= lr * gc
        return cls(a=round(a, 6), b=round(b, 6), c=round(c, 6))

    def to_dict(self) -> dict[str, Any]:
        return {"kind": "beta", "a": self.a, "b": self.b, "c": self.c}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BetaCalibrator:
        return cls(a=float(data["a"]), b=float(data["b"]), c=float(data["c"]))


def _pava_isotonic(pairs: Sequence[tuple[float, float, float]]) -> list[tuple[float, float, float]]:
    """Weighted Pool-Adjacent-Violators isotonic regression returning `(score_hi, p, total_w)`."""
    blocks: list[list[float]] = []
    for s, y, w in pairs:
        blocks.append([s, w * y, w])
        while len(blocks) >= 2:
            if blocks[-2][1] / blocks[-2][2] <= blocks[-1][1] / blocks[-1][2]:
                break
            b = blocks.pop()
            blocks[-1][0] = b[0]
            blocks[-1][1] += b[1]
            blocks[-1][2] += b[2]
    return [(b[0], b[1] / b[2], b[2]) for b in blocks]


@dataclass(frozen=True)
class InductiveVennAbers:
    """Layer 3 IVAP lookup table returning the conservative lower probability bound `p0`."""

    knots: tuple[tuple[float, float, float], ...]  # (score_threshold, p0, p1)

    def predict_bounds(self, score: float) -> tuple[float, float]:
        if not self.knots:
            return (0.0, 1.0)
        s = clamp01(score)
        for thr, p0, p1 in self.knots:
            if s <= thr:
                return (p0, p1)
        _, p0, p1 = self.knots[-1]
        return (p0, p1)

    def predict(self, score: float) -> float:
        return self.predict_bounds(score)[0]

    @classmethod
    def fit(
        cls,
        scores: Sequence[float],
        labels: Sequence[int],
        *,
        weights: Sequence[float] | None = None,
        max_knots: int = 256,
    ) -> InductiveVennAbers:
        if not scores or len(scores) != len(labels):
            return cls(knots=((1.0, 0.0, 1.0),))
        n = len(scores)
        ws = [max(1e-9, float(w)) for w in weights] if weights is not None else [1.0] * n
        data = sorted((clamp01(s), 1.0 if int(y) else 0.0, w) for s, y, w in zip(scores, labels, ws, strict=False))
        base_blocks = _pava_isotonic(data)
        grid: list[float] = [b[0] for b in base_blocks]
        if len(grid) > max_knots:
            step = len(grid) / float(max_knots)
            grid = [grid[min(len(grid) - 1, int(i * step))] for i in range(max_knots)]
            grid[-1] = base_blocks[-1][0]
        knots: list[tuple[float, float, float]] = []
        w_unit = sum(ws) / max(1, len(ws))
        for thr in grid:
            aug0 = sorted(data + [(thr, 0.0, w_unit)])
            aug1 = sorted(data + [(thr, 1.0, w_unit)])
            p0 = next((p for hi, p, _ in _pava_isotonic(aug0) if thr <= hi), 0.0)
            p1 = next((p for hi, p, _ in _pava_isotonic(aug1) if thr <= hi), 1.0)
            knots.append((round(thr, 6), round(clamp01(min(p0, p1)), 6), round(clamp01(max(p0, p1)), 6)))
        return cls(knots=tuple(knots))

    def to_dict(self) -> dict[str, Any]:
        return {"kind": "ivap", "knots": [list(k) for k in self.knots]}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> InductiveVennAbers:
        return cls(knots=tuple((float(k[0]), float(k[1]), float(k[2])) for k in data["knots"]))
