"""Isolated inference evaluation and CascadeRouter Gradual Offloading measurement."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from adapters.ocr.cascade.cascade import CascadePolicy, CascadeRouter, CascadeScheme
from adapters.wire import require
from ops.scratch import Scratch

from . import isolate
from .amendments import FileJournal, catalog_to_versions, load_amendment_bundle, load_workspace_state
from .offload import measure_cascade_offloading
from .registry import Registry
from .trainers.registry import TrainerRegistry, default_trainer_registry


def evaluate_predictions(
    branch: str,
    validation_items: list[dict[str, Any]],
    preds: Mapping[str, list[Any]],
    *,
    threshold: float = 0.85,
) -> tuple[list[Any], int, int, list[dict[str, Any]]]:
    """Route predictions through `CascadeRouter` and count correct pairs and address errors."""
    router = CascadeRouter()
    policy = CascadePolicy(
        scheme=CascadeScheme.CPU_HYBRID_AGENT,
        threshold=threshold,
        agent_grant=True,
        preferred_agent="agy",
    )
    reports = []
    correct_count = 0
    wrong_address = 0
    details = []
    for item in validation_items:
        stem = str(item["crop_sha"])
        raw_ans, ms, err = preds.get(stem, [None, 0.0, "missing_prediction"])
        gold_label = str(item["label"])
        if item.get("address") is None:
            wrong_address += 1

        if branch == "critic_v2":
            if "is_error" in item:
                gold_err = bool(item["is_error"])
            elif "y1" in item:
                gold_err = str(item["y1"]).strip().casefold() != gold_label.strip().casefold()
            else:
                raise ValueError(f"missing_critic_error_label:{stem}")
            if err is None and isinstance(raw_ans, dict):
                p_err = float(raw_ans.get("p_err", 0.5))
                conf = float(raw_ans.get("score", max(0.0, min(1.0, 1.0 - p_err))))
                pred_err = p_err >= 0.5
                pred_text = "err" if pred_err else "ok"
                is_correct = pred_err == gold_err
            elif err is None and raw_ans is not None:
                prob = float(raw_ans)
                pred_err = prob >= 0.5
                conf = max(prob, 1.0 - prob)
                pred_text = "err" if pred_err else "ok"
                is_correct = pred_err == gold_err
            else:
                conf = 0.0
                pred_text = ""
                is_correct = False
            readings = {"prepared": {"text": pred_text, "words": [2]}} if pred_text else {}
            critic_scores: dict[int, float] | None = {0: conf}
        else:
            if err is None and isinstance(raw_ans, dict):
                words = raw_ans.get("words") or ()
                pred_text = " ".join(str(w.get("text", "")).strip() for w in words).strip()
            else:
                pred_text = " ".join(str(raw_ans).split()) if (err is None and raw_ans is not None) else ""
            norm_gold = " ".join(gold_label.split())
            is_correct = pred_text == norm_gold
            readings = {"prepared": {"text": pred_text, "words": [2]}} if pred_text else {}
            if item.get("secondary_reading"):
                readings["ocr"] = {"text": str(item["secondary_reading"]), "words": [2]}
            conf = 0.92 if (pred_text and err is None) else 0.0
            critic_scores = {0: conf}

        if is_correct:
            correct_count += 1

        records = [
            {"kind": "region", "status": "OK"},
            {"kind": "word", "text": pred_text, "confidence": conf * 100.0},
            {
                "kind": "cell",
                "rows": [0, 1],
                "columns": [0, 1],
                "confidence": conf,
                "readings": readings,
            },
        ]
        rep = router.route_page(
            records,
            policy=policy,
            address_base=item.get("address") or {"page": 1},
            critic_scores=critic_scores,
        )
        reports.append(rep)
        details.append(
            {
                "id": item.get("id", stem[:12]),
                "family": item.get("family"),
                "correct": is_correct,
                "action": rep.decisions[0].action if rep.decisions else "gap",
                "confidence": round(conf, 4),
                "ms": ms,
                "error": err,
            }
        )
    return reports, correct_count, wrong_address, details


def _write_eval_metadata(inputs_dir: Path, validation_items: list[dict[str, Any]]) -> None:
    meta_map = {
        str(item.get("crop_sha") or item.get("id") or f"item_{idx}"): {
            "y1": str(item.get("y1") or ""),
            "y2": str(item.get("y2") or ""),
            "ctc_stats": item.get("ctc_stats"),
            "mixed_script": bool(item.get("mixed_script", False)),
            "features": item.get("features"),
        }
        for idx, item in enumerate(validation_items)
    }
    (inputs_dir / "metadata.json").write_text(json.dumps(meta_map, ensure_ascii=False), encoding="utf-8")


def _compute_critic_aurocs(
    branch: str,
    validation_items: list[dict[str, Any]],
    base_preds: Mapping[str, list[Any]],
    tuned_preds: Mapping[str, list[Any]],
) -> dict[str, float]:
    if branch != "critic_v2":
        return {}
    from adapters.ocr.engines.critic_v2_features import compute_auroc

    def _score(preds_map: Mapping[str, list[Any]]) -> float:
        probs, labels = [], []
        for item in validation_items:
            stem = str(item["crop_sha"])
            raw_ans, _ms, err = preds_map.get(stem, [None, 0.0, "missing"])
            gold_err = int(
                bool(item["is_error"])
                if "is_error" in item
                else (str(item["y1"]).strip().casefold() != str(item["label"]).strip().casefold())
            )
            p_err = float(raw_ans.get("p_err", 0.5)) if (err is None and isinstance(raw_ans, dict)) else 0.5
            probs.append(p_err)
            labels.append(gold_err)
        return round(compute_auroc(probs, labels), 4)

    return {"baseline_auroc": _score(base_preds), "tuned_auroc": _score(tuned_preds)}


def cmd_evaluate(
    bundle_dir: Path,
    workspace: Path,
    *,
    branch: str,
    base_key: str | None = None,
    tuned_key: str | None = None,
    threshold: float = 0.85,
    env_dir: Path | None = None,
    tess_dir: Path | None = None,
    allow_system_python: bool = False,
    journal: FileJournal | None = None,
    clock: Any = None,
    trainer_registry: TrainerRegistry | None = None,
) -> dict[str, Any]:
    """Run isolated inference for base vs tuned and measure Gradual Offloading via plugin."""
    treg = trainer_registry or default_trainer_registry()
    plugin = treg.require(branch)
    branch_id = plugin.spec.family_id
    kwargs: dict[str, Any] = {"journal": journal}
    if clock is not None:
        kwargs["clock"] = clock
    auth, _j, resolve_crop, meta = load_amendment_bundle(bundle_dir, **kwargs)
    validation_items = meta["validation"]
    require(validation_items, "empty validation set")

    state = load_workspace_state(workspace)
    datasets = {digest: Path(p) for digest, p in (state.get("datasets") or {}).items()}
    catalog = catalog_to_versions(state.get("catalog") or {})
    reg = Registry(workspace / "models", auth, datasets, state_path=workspace / "state.json")
    b_key, t_key = base_key or f"{branch_id}-base", tuned_key or f"{branch_id}-tuned"
    require(b_key in catalog and t_key in catalog, "missing model versions")
    base_ver, tuned_ver = catalog[b_key], catalog[t_key]
    reg.resolve(base_ver)
    reg.resolve(tuned_ver)
    op = plugin.spec.infer_op

    with Scratch() as tmp:
        inputs_dir = Path(tmp) / "inputs"
        inputs_dir.mkdir(mode=0o700)
        for item in validation_items:
            if item.get("crop_sha"):
                (inputs_dir / f"{item['crop_sha']}.png").write_bytes(resolve_crop(item))
        _write_eval_metadata(inputs_dir, validation_items)
        base_out, tuned_out = Path(tmp) / "base_infer", Path(tmp) / "tuned_infer"
        infer_kw: dict[str, Any] = {"env_dir": env_dir, "tess_dir": tess_dir}
        if allow_system_python:
            infer_kw["allow_system_python"] = True
        isolate.infer(op, base_ver.path(reg.root), inputs_dir, base_out, **infer_kw)
        isolate.infer(op, tuned_ver.path(reg.root), inputs_dir, tuned_out, **infer_kw)
        base_preds = json.loads((base_out / "results.json").read_text(encoding="utf-8"))
        tuned_preds = json.loads((tuned_out / "results.json").read_text(encoding="utf-8"))

    if branch_id in ("critic_v2", "l1_lora"):
        base_reps, base_ok, base_wa, base_det = evaluate_predictions(
            branch_id, validation_items, base_preds, threshold=threshold
        )
        tuned_reps, tuned_ok, tuned_wa, tuned_det = evaluate_predictions(
            branch_id, validation_items, tuned_preds, threshold=threshold
        )
        offload = measure_cascade_offloading(
            base_reps,
            tuned_reps,
            baseline_correct=base_ok,
            tuned_correct=tuned_ok,
            baseline_wrong_address=base_wa,
            tuned_wrong_address=tuned_wa,
        )
        return {
            "action": "evaluate",
            "branch": branch_id,
            "validation_count": len(validation_items),
            "threshold": threshold,
            "offloading": offload,
            **_compute_critic_aurocs(branch_id, validation_items, base_preds, tuned_preds),
            "baseline_details": base_det,
            "tuned_details": tuned_det,
        }

    eval_res = plugin.evaluate(validation_items, base_preds, tuned_preds, threshold=threshold)
    return {
        "action": "evaluate",
        "branch": branch_id,
        "validation_count": eval_res.validation_count,
        "threshold": threshold,
        "offloading": eval_res.offloading,
        "metrics": eval_res.metrics,
        "tuned_details": list(eval_res.details),
    }
