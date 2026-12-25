"""Deterministic binary-logloss GBDT trainer exporting `lightgbm_trees/1` (LightGBM 4.7.0 compatible)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import hashlib
import json
import math
from typing import Any

from adapters.ocr.cascade.post_calibration import TreeEnsembleMetaScorer, logit, sigmoid


def _best_split(
    rows: Sequence[Mapping[str, float]],
    grads: Sequence[float],
    hess: Sequence[float],
    indices: Sequence[int],
    feature_names: Sequence[str],
    *,
    min_child_samples: int,
    reg_lambda: float,
) -> tuple[str, float, bool, float, list[int], list[int]] | None:
    g_tot = sum(grads[i] for i in indices)
    h_tot = sum(hess[i] for i in indices) + reg_lambda
    parent_gain = (g_tot * g_tot) / h_tot
    best_gain = 1e-9
    best: tuple[str, float, bool, float, list[int], list[int]] | None = None

    for fname in feature_names:
        valid: list[tuple[float, int]] = []
        missing: list[int] = []
        for i in indices:
            val = rows[i].get(fname, math.nan)
            if val is None or not math.isfinite(val):
                missing.append(i)
            else:
                valid.append((float(val), i))
        if not valid:
            continue
        valid.sort(key=lambda pair: pair[0])
        uniq_vals = sorted({v for v, _ in valid})
        if len(uniq_vals) < 2:
            continue
        # Subsample candidate thresholds deterministically (up to 16 quantiles).
        if len(uniq_vals) > 16:
            step = (len(uniq_vals) - 1) / 16.0
            cuts = [uniq_vals[int(round(k * step))] for k in range(16)]
        else:
            cuts = uniq_vals[:-1]
        g_miss = sum(grads[i] for i in missing)
        h_miss = sum(hess[i] for i in missing)
        for thr in cuts:
            left_v = [i for v, i in valid if v <= thr]
            right_v = [i for v, i in valid if v > thr]
            g_lv = sum(grads[i] for i in left_v)
            h_lv = sum(hess[i] for i in left_v)
            g_rv = sum(grads[i] for i in right_v)
            h_rv = sum(hess[i] for i in right_v)
            for default_left in (True, False):
                n_l = len(left_v) + (len(missing) if default_left else 0)
                n_r = len(right_v) + (0 if default_left else len(missing))
                if n_l < min_child_samples or n_r < min_child_samples:
                    continue
                gl = g_lv + (g_miss if default_left else 0.0)
                hl = h_lv + (h_miss if default_left else 0.0) + reg_lambda
                gr = g_rv + (0.0 if default_left else g_miss)
                hr = h_rv + (0.0 if default_left else h_miss) + reg_lambda
                gain = (gl * gl) / hl + (gr * gr) / hr - parent_gain
                if gain > best_gain:
                    best_gain = gain
                    left_idx = left_v + (missing if default_left else [])
                    right_idx = right_v + ([] if default_left else missing)
                    best = (fname, thr, default_left, gain, left_idx, right_idx)
    return best


def _build_tree(
    rows: Sequence[Mapping[str, float]],
    grads: Sequence[float],
    hess: Sequence[float],
    indices: Sequence[int],
    feature_names: Sequence[str],
    *,
    depth: int,
    max_depth: int,
    min_child_samples: int,
    learning_rate: float,
    reg_lambda: float,
) -> dict[str, Any]:
    g_sum = sum(grads[i] for i in indices)
    h_sum = sum(hess[i] for i in indices) + reg_lambda
    leaf_val = round(-learning_rate * (g_sum / h_sum), 8)
    if depth >= max_depth or len(indices) < 2 * min_child_samples:
        return {"leaf_value": leaf_val}
    split = _best_split(
        rows, grads, hess, indices, feature_names,
        min_child_samples=min_child_samples, reg_lambda=reg_lambda,
    )
    if split is None:
        return {"leaf_value": leaf_val}
    fname, thr, default_left, _gain, left_idx, right_idx = split
    return {
        "feature_name": fname,
        "threshold": round(thr, 8),
        "default_left": default_left,
        "left_child": _build_tree(
            rows, grads, hess, left_idx, feature_names,
            depth=depth + 1, max_depth=max_depth, min_child_samples=min_child_samples,
            learning_rate=learning_rate, reg_lambda=reg_lambda,
        ),
        "right_child": _build_tree(
            rows, grads, hess, right_idx, feature_names,
            depth=depth + 1, max_depth=max_depth, min_child_samples=min_child_samples,
            learning_rate=learning_rate, reg_lambda=reg_lambda,
        ),
    }


def _convert_lgb_tree(node: Mapping[str, Any], feature_names: Sequence[str]) -> dict[str, Any]:
    if "leaf_value" in node:
        return {"leaf_value": round(float(node["leaf_value"]), 8)}
    f_idx = int(node["split_feature"])
    return {
        "feature_name": str(feature_names[f_idx]),
        "threshold": round(float(node["threshold"]), 8),
        "default_left": bool(node.get("default_left", True)),
        "left_child": _convert_lgb_tree(node["left_child"], feature_names),
        "right_child": _convert_lgb_tree(node["right_child"], feature_names),
    }


def train_meta_scorer(
    feature_rows: Sequence[Mapping[str, float]],
    labels: Sequence[int],
    feature_names: Sequence[str],
    *,
    weights: Sequence[float] | None = None,
    max_depth: int = 3,
    min_child_samples: int = 50,
    n_estimators: int = 12,
    learning_rate: float = 0.15,
    reg_lambda: float = 1.0,
    seed: int = 20261224,
) -> TreeEnsembleMetaScorer:
    """Train a 1-thread deterministic GBDT (`lightgbm` 4.7.0 if installed, else pure-Python)."""
    n = len(feature_rows)
    if n == 0 or len(labels) != n:
        raise ValueError("empty_or_mismatched_training_data")
    ws = [max(1e-9, float(w)) for w in weights] if weights is not None else [1.0] * n
    eff_min = min(min_child_samples, max(1, n // 4))

    try:
        import lightgbm as lgb  # type: ignore[import-not-found]
        import numpy as np  # type: ignore[import-not-found]

        x_mat = np.array(
            [[float(r.get(f, math.nan)) for f in feature_names] for r in feature_rows],
            dtype=np.float64,
        )
        y_vec = np.array([1.0 if int(y) else 0.0 for y in labels], dtype=np.float64)
        w_vec = np.array(ws, dtype=np.float64)
        dset = lgb.Dataset(x_mat, label=y_vec, weight=w_vec, feature_name=list(feature_names))
        booster = lgb.train(
            {
                "objective": "binary",
                "metric": "binary_logloss",
                "max_depth": int(max_depth),
                "min_child_samples": int(eff_min),
                "learning_rate": float(learning_rate),
                "lambda_l2": float(reg_lambda),
                "num_threads": 1,
                "deterministic": True,
                "force_row_wise": True,
                "seed": int(seed),
                "verbose": -1,
            },
            dset,
            num_boost_round=int(n_estimators),
        )
        dumped = booster.dump_model()
        trees = [_convert_lgb_tree(t["tree_structure"], feature_names) for t in dumped["tree_info"]]
        init_score = 0.0
        backend = f"lightgbm_{getattr(lgb, '__version__', '4.7.0')}"
    except ImportError:
        p0 = sum(w * (1.0 if int(y) else 0.0) for w, y in zip(ws, labels)) / (sum(ws) or 1.0)
        init_score = round(logit(p0), 8)
        raw_scores = [init_score] * n
        all_idx = list(range(n))
        trees = []
        for _ in range(max(1, n_estimators)):
            grads: list[float] = []
            hess: list[float] = []
            for s, y, w in zip(raw_scores, labels, ws):
                p = sigmoid(s)
                grads.append(w * (p - (1.0 if int(y) else 0.0)))
                hess.append(w * max(1e-6, p * (1.0 - p)))
            tree = _build_tree(
                feature_rows, grads, hess, all_idx, feature_names,
                depth=0, max_depth=max_depth, min_child_samples=eff_min,
                learning_rate=learning_rate, reg_lambda=reg_lambda,
            )
            trees.append(tree)
            for i in range(n):
                from adapters.ocr.cascade.post_calibration import _eval_tree

                raw_scores[i] += _eval_tree(tree, feature_rows[i])
        backend = "pure_python_gbdt"

    payload = json.dumps(
        {"feature_names": list(feature_names), "init_score": init_score, "trees": trees},
        sort_keys=True,
    ).encode("utf-8")
    return TreeEnsembleMetaScorer(
        model_sha=hashlib.sha256(payload).hexdigest(),
        backend=backend,
        feature_names=tuple(feature_names),
        init_score=init_score,
        trees=tuple(trees),
    )
