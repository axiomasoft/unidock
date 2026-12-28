"""Dataset specs, corruption/eval helpers, and threshold calibration for `synthetic_train`."""

from __future__ import annotations

import os
import random
import shutil
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from PIL import Image

from adapters.ocr.engines.critic_v2 import (
    MultiTaskCellCriticV2Model,
    compute_auroc,
    compute_ece,
)


def _link_or_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def _corrupt_text(text: str, defects: dict[str, int], rng: random.Random) -> str:
    if not text:
        return "0"
    if defects.get("comma_vs_dot") and "," in text:
        return text.replace(",", ".", 1)
    if defects.get("missing_minus") and text.startswith(("-", "−")):
        return text[1:]
    if defects.get("unit_confusion") and len(text) >= 2:
        return text[:-1] + "?"
    if rng.random() < 0.5 and len(text) >= 2:
        return text[:-1] + rng.choice(("1", "8", "0"))
    return text + "|"


def _synthesize_ctc_from_conf(w_min: float, w_mean: float) -> dict[str, float]:
    """Match CascadeRouter.collect_critic_scores word-confidence -> CTC proxy formula."""
    from adapters.common.text import synthesize_ctc_stats_from_summary

    return synthesize_ctc_stats_from_summary(w_min, w_mean)


def _eval_critic_on_val(
    model: MultiTaskCellCriticV2Model,
    dataset_dir: Path,
    val_rows: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    probs: list[float] = []
    confs: list[float] = []
    labels: list[int] = []
    latencies: list[float] = []
    for r in val_rows:
        with Image.open(dataset_dir / r["file"]) as im:
            rgb = im.convert("RGB")
            t0 = time.perf_counter_ns()
            pred = model.predict(
                rgb,
                str(r["y1"]),
                str(r["y2"]),
                ctc_stats=r["ctc_stats"],
                mixed_script=bool(r["mixed_script"]),
            )
            latencies.append((time.perf_counter_ns() - t0) / 1_000_000.0)
        probs.append(pred.p_err)
        confs.append(pred.confidence)
        labels.append(int(r["is_error"]))
    lat_sorted = sorted(latencies)
    p95 = lat_sorted[min(len(lat_sorted) - 1, int(len(lat_sorted) * 0.95))] if lat_sorted else 0.0
    return {
        "val_count": len(val_rows),
        "val_auroc": round(compute_auroc(probs, labels), 4),
        "val_ece": round(compute_ece(probs, labels), 4),
        "latency_ms_mean": round(sum(latencies) / max(1, len(latencies)), 4),
        "latency_ms_p95": round(p95, 4),
        "probs": probs,
        "confs": confs,
        "labels": labels,
    }


def calibrate_cascade_threshold(
    confs: Sequence[float],
    labels: Sequence[int],
    *,
    max_clean_escalation: float = 0.05,
) -> dict[str, Any]:
    """Sweep confidence threshold keeping false escalation on clean cells under target."""
    clean_confs = [c for c, y in zip(confs, labels, strict=False) if y == 0]
    err_confs = [c for c, y in zip(confs, labels, strict=False) if y == 1]
    best: dict[str, Any] | None = None
    for step in range(50, 99):
        thr = step / 100.0
        clean_esc = sum(1 for c in clean_confs if c < thr) / max(1, len(clean_confs))
        err_recall = sum(1 for c in err_confs if c < thr) / max(1, len(err_confs))
        if clean_esc <= max_clean_escalation:
            cand = {
                "threshold": round(thr, 2),
                "clean_escalation_rate": round(clean_esc, 4),
                "error_recall": round(err_recall, 4),
                "total_escalation_rate": round(sum(1 for c in confs if c < thr) / max(1, len(confs)), 4),
                "target_met": True,
            }
            if (
                best is None
                or cand["error_recall"] > best["error_recall"]
                or (cand["error_recall"] == best["error_recall"] and cand["threshold"] > best["threshold"])
            ):
                best = cand
    if best is None:
        thr = 0.5
        best = {
            "threshold": thr,
            "clean_escalation_rate": round(sum(1 for c in clean_confs if c < thr) / max(1, len(clean_confs)), 4),
            "error_recall": round(sum(1 for c in err_confs if c < thr) / max(1, len(err_confs)), 4),
            "total_escalation_rate": round(sum(1 for c in confs if c < thr) / max(1, len(confs)), 4),
            "target_met": False,
        }
    return best
