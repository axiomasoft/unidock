"""Deterministic FiLM + Kendall-Gal-Cipolla optimization loops for MultiTaskCellCriticV2."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image

from adapters.ocr.engines.critic_v2 import (
    DEFECT_HEAD_NAMES,
    NUM_META_FEATURES,
    VISUAL_EMBED_DIM,
    MultiTaskCellCriticV2Model,
    encode_candidate_1d_cnn,
    extract_meta_features,
    focal_bce_loss,
    preprocess_rgb_crop,
)
from tools.learning.io_utils import sigmoid

LOG_VAR_CLIP = 4.0

__all__ = [
    "LOG_VAR_CLIP",
    "PreparedSample",
    "compose_fused",
    "extract_label_text",
    "polish_head_a",
    "prepare_samples",
    "run_training_epochs",
]


@dataclass(frozen=True)
class PreparedSample:
    visual: tuple[float, ...]
    meta: tuple[float, ...]
    cand_tail: tuple[float, ...]
    y_err: int
    defects: tuple[int, ...]
    verifier: tuple[int, int, int]


def extract_label_text(raw: Any) -> str:
    if isinstance(raw, dict):
        return str(raw.get("text") or "")
    return str(raw or "")


def prepare_samples(
    base_dir: Path,
    train_rows: Sequence[Mapping[str, Any]],
) -> tuple[list[PreparedSample], int, int]:
    samples: list[PreparedSample] = []
    n_pos = 0
    for r in train_rows:
        label_txt = extract_label_text(r.get("label"))
        y1 = str(r.get("y1") if r.get("y1") is not None else label_txt)
        y2 = str(r.get("y2") or "")
        with Image.open(base_dir / r["file"]) as im:
            resized, visual = preprocess_rgb_crop(im)
            meta = extract_meta_features(
                im,
                y1,
                y2,
                ctc_stats=r.get("ctc_stats"),
                mixed_script=bool(r.get("mixed_script", False)),
                resized_rgb=resized,
            )
        e1 = encode_candidate_1d_cnn(y1)
        e2 = encode_candidate_1d_cnn(y2)
        if "is_error" in r:
            y_err = int(bool(r["is_error"]))
        elif "y1" in r:
            y_err = int(y1.strip().casefold() != label_txt.strip().casefold())
        else:
            y_err = 0
        n_pos += y_err
        def_map = r.get("defects") or {}
        defects = tuple(int(bool(def_map.get(name, 0))) for name in DEFECT_HEAD_NAMES)
        ver = r.get("verifier") or {}
        ver_lbl = (
            int(bool(ver.get("ok_1", 1 - y_err))),
            int(bool(ver.get("ok_2", 1 - y_err))),
            int(bool(ver.get("y1_gt_y2", 1 - y_err))),
        )
        samples.append(PreparedSample(tuple(visual), tuple(meta), (*e1, *e2), y_err, defects, ver_lbl))
    return samples, n_pos, len(samples) - n_pos


def compose_fused(model: MultiTaskCellCriticV2Model, s: PreparedSample) -> list[float]:
    mod_scale = sum(w * m for w, m in zip(model.film_scale_w, s.meta, strict=False))
    modulated = [
        (model.film_gamma_b[i] + mod_scale) * s.visual[i] + model.film_beta_b[i] for i in range(VISUAL_EMBED_DIM)
    ]
    return [*modulated, *s.meta, *s.cand_tail]


def _apply_updates(
    model: MultiTaskCellCriticV2Model,
    base_model: MultiTaskCellCriticV2Model,
    *,
    n: float,
    lr: float,
    l2_sp_alpha: float,
    grads: Mapping[str, Any],
    mean_losses: tuple[float, float, float],
    s_clamped: Sequence[float],
) -> None:
    d = len(model.w_a)
    g_wa, g_ba = grads["wa"], float(grads["ba"])
    g_wb, g_bb = grads["wb"], grads["bb"]
    g_wc, g_bc = grads["wc"], grads["bc"]
    g_fg, g_fb, g_fs = grads["fg"], grads["fb"], grads["fs"]

    for j in range(d):
        model.w_a[j] -= lr * ((g_wa[j] / n) + l2_sp_alpha * (model.w_a[j] - base_model.w_a[j]))
    model.b_a -= lr * (g_ba / n)
    for h_idx in range(len(DEFECT_HEAD_NAMES)):
        for j in range(d):
            model.w_b[h_idx][j] -= lr * (
                (g_wb[h_idx][j] / n) + l2_sp_alpha * (model.w_b[h_idx][j] - base_model.w_b[h_idx][j])
            )
        model.b_b[h_idx] -= lr * (g_bb[h_idx] / n)
    for c_idx in range(3):
        for j in range(d):
            model.w_c[c_idx][j] -= lr * (
                (g_wc[c_idx][j] / n) + l2_sp_alpha * (model.w_c[c_idx][j] - base_model.w_c[c_idx][j])
            )
        model.b_c[c_idx] -= lr * (g_bc[c_idx] / n)

    lr_film = lr * 0.5
    for k in range(VISUAL_EMBED_DIM):
        model.film_gamma_b[k] -= lr_film * (
            (g_fg[k] / n) + l2_sp_alpha * (model.film_gamma_b[k] - base_model.film_gamma_b[k])
        )
        model.film_beta_b[k] -= lr_film * (
            (g_fb[k] / n) + l2_sp_alpha * (model.film_beta_b[k] - base_model.film_beta_b[k])
        )
    for m in range(NUM_META_FEATURES):
        model.film_scale_w[m] -= lr_film * (
            (g_fs[m] / n) + l2_sp_alpha * (model.film_scale_w[m] - base_model.film_scale_w[m])
        )

    lr_logvar = lr * 0.25
    for t in range(3):
        grad_s = 0.5 * (1.0 - math.exp(-s_clamped[t]) * mean_losses[t])
        grad_s += l2_sp_alpha * (model.log_vars[t] - base_model.log_vars[t])
        model.log_vars[t] = max(-LOG_VAR_CLIP, min(LOG_VAR_CLIP, model.log_vars[t] - lr_logvar * grad_s))


def _step_epoch_python(
    model: MultiTaskCellCriticV2Model,
    base_model: MultiTaskCellCriticV2Model,
    samples: Sequence[PreparedSample],
    *,
    pos_w: float,
    neg_w: float,
    focal_gamma: float,
    lr: float,
    l2_sp_alpha: float,
) -> tuple[float, float, float]:
    d, n_def, n = len(model.w_a), len(DEFECT_HEAD_NAMES), float(len(samples))
    s_clamped = [max(-LOG_VAR_CLIP, min(LOG_VAR_CLIP, float(v))) for v in model.log_vars]
    w_task = [0.5 * math.exp(-sv) for sv in s_clamped]
    g_wa, g_ba = [0.0] * d, 0.0
    g_wb, g_bb = [[0.0] * d for _ in range(n_def)], [0.0] * n_def
    g_wc, g_bc = [[0.0] * d for _ in range(3)], [0.0] * 3
    g_fg, g_fb, g_fs = [0.0] * VISUAL_EMBED_DIM, [0.0] * VISUAL_EMBED_DIM, [0.0] * NUM_META_FEATURES
    loss_a = loss_b = loss_c = 0.0

    for s in samples:
        feat = compose_fused(model, s)
        d_vis = [0.0] * VISUAL_EMBED_DIM
        p_a = sigmoid(model.b_a + sum(w * x for w, x in zip(model.w_a, feat, strict=False)))
        cls_w = pos_w if s.y_err == 1 else neg_w
        loss_a += cls_w * focal_bce_loss(p_a, float(s.y_err), gamma=focal_gamma)
        p_t = p_a if s.y_err == 1 else (1.0 - p_a)
        err_a = w_task[0] * cls_w * max(0.05, (1.0 - p_t) ** focal_gamma) * (p_a - s.y_err)
        for j in range(d):
            g_wa[j] += err_a * feat[j]
        g_ba += err_a
        for k in range(VISUAL_EMBED_DIM):
            d_vis[k] += err_a * model.w_a[k]

        for h_idx in range(n_def):
            p_b = sigmoid(model.b_b[h_idx] + sum(w * x for w, x in zip(model.w_b[h_idx], feat, strict=False)))
            yt = float(s.defects[h_idx])
            loss_b += focal_bce_loss(p_b, yt, gamma=focal_gamma) / n_def
            err_b = (w_task[1] / n_def) * (p_b - yt)
            for j in range(d):
                g_wb[h_idx][j] += err_b * feat[j]
            g_bb[h_idx] += err_b
            for k in range(VISUAL_EMBED_DIM):
                d_vis[k] += err_b * model.w_b[h_idx][k]

        for c_idx in range(3):
            p_c = sigmoid(model.b_c[c_idx] + sum(w * x for w, x in zip(model.w_c[c_idx], feat, strict=False)))
            yt = float(s.verifier[c_idx])
            loss_c += focal_bce_loss(p_c, yt, gamma=0.0) / 3.0
            err_c = (w_task[2] / 3.0) * (p_c - yt)
            for j in range(d):
                g_wc[c_idx][j] += err_c * feat[j]
            g_bc[c_idx] += err_c
            for k in range(VISUAL_EMBED_DIM):
                d_vis[k] += err_c * model.w_c[c_idx][k]

        d_mod_scale = 0.0
        for k in range(VISUAL_EMBED_DIM):
            dv = d_vis[k]
            g_fg[k] += dv * s.visual[k]
            g_fb[k] += dv
            d_mod_scale += dv * s.visual[k]
        for m in range(NUM_META_FEATURES):
            g_fs[m] += d_mod_scale * s.meta[m]

    mean_losses = (loss_a / n, loss_b / n, loss_c / n)
    _apply_updates(
        model,
        base_model,
        n=n,
        lr=lr,
        l2_sp_alpha=l2_sp_alpha,
        grads={
            "wa": g_wa,
            "ba": g_ba,
            "wb": g_wb,
            "bb": g_bb,
            "wc": g_wc,
            "bc": g_bc,
            "fg": g_fg,
            "fb": g_fb,
            "fs": g_fs,
        },
        mean_losses=mean_losses,
        s_clamped=s_clamped,
    )
    return mean_losses


def _try_run_numpy_epochs(
    model: MultiTaskCellCriticV2Model,
    base_model: MultiTaskCellCriticV2Model,
    samples: Sequence[PreparedSample],
    *,
    epochs: int,
    pos_w: float,
    neg_w: float,
    focal_gamma: float,
    lr: float,
    l2_sp_alpha: float,
) -> tuple[float, float, float] | None:
    try:
        import numpy as np
    except ImportError:
        return None

    vis = np.asarray([s.visual for s in samples], dtype=np.float64)
    meta = np.asarray([s.meta for s in samples], dtype=np.float64)
    tail = np.asarray([s.cand_tail for s in samples], dtype=np.float64)
    y_err = np.asarray([float(s.y_err) for s in samples], dtype=np.float64)
    y_def = np.asarray([s.defects for s in samples], dtype=np.float64)
    y_ver = np.asarray([s.verifier for s in samples], dtype=np.float64)
    cls_w = np.where(y_err > 0.5, pos_w, neg_w)
    n, n_def = float(len(samples)), float(len(DEFECT_HEAD_NAMES))

    def _sig(z: Any) -> Any:
        return 1.0 / (1.0 + np.exp(-np.clip(z, -35.0, 35.0)))

    def _focal(p: Any, y: Any, gamma: float) -> Any:
        pc = np.clip(p, 1e-7, 1.0 - 1e-7)
        pt = np.where(y >= 0.5, pc, 1.0 - pc)
        return -((1.0 - pt) ** gamma) * np.log(pt)

    mean_losses = (0.0, 0.0, 0.0)
    for _ in range(max(1, epochs)):
        s_clamped = [max(-LOG_VAR_CLIP, min(LOG_VAR_CLIP, float(v))) for v in model.log_vars]
        w_task = [0.5 * math.exp(-sv) for sv in s_clamped]
        fg = np.asarray(model.film_gamma_b, dtype=np.float64)
        fb = np.asarray(model.film_beta_b, dtype=np.float64)
        fs = np.asarray(model.film_scale_w, dtype=np.float64)
        feat = np.concatenate([(fg[None, :] + (meta @ fs)[:, None]) * vis + fb[None, :], meta, tail], axis=1)

        wa = np.asarray(model.w_a, dtype=np.float64)
        wb = np.asarray(model.w_b, dtype=np.float64)
        wc = np.asarray(model.w_c, dtype=np.float64)
        p_a = _sig(model.b_a + feat @ wa)
        p_b = _sig(np.asarray(model.b_b, dtype=np.float64)[None, :] + feat @ wb.T)
        p_c = _sig(np.asarray(model.b_c, dtype=np.float64)[None, :] + feat @ wc.T)

        mean_losses = (
            float(np.sum(cls_w * _focal(p_a, y_err, focal_gamma))) / n,
            float(np.sum(_focal(p_b, y_def, focal_gamma))) / (n * n_def),
            float(np.sum(_focal(p_c, y_ver, 0.0))) / (n * 3.0),
        )
        p_t = np.where(y_err > 0.5, p_a, 1.0 - p_a)
        err_a = w_task[0] * cls_w * np.maximum(0.05, (1.0 - p_t) ** focal_gamma) * (p_a - y_err)
        err_b = (w_task[1] / n_def) * (p_b - y_def)
        err_c = (w_task[2] / 3.0) * (p_c - y_ver)
        d_vis = (
            err_a[:, None] * wa[None, :VISUAL_EMBED_DIM]
            + err_b @ wb[:, :VISUAL_EMBED_DIM]
            + err_c @ wc[:, :VISUAL_EMBED_DIM]
        )
        _apply_updates(
            model,
            base_model,
            n=n,
            lr=lr,
            l2_sp_alpha=l2_sp_alpha,
            grads={
                "wa": (err_a @ feat).tolist(),
                "ba": float(np.sum(err_a)),
                "wb": (err_b.T @ feat).tolist(),
                "bb": np.sum(err_b, axis=0).tolist(),
                "wc": (err_c.T @ feat).tolist(),
                "bc": np.sum(err_c, axis=0).tolist(),
                "fg": np.sum(d_vis * vis, axis=0).tolist(),
                "fb": np.sum(d_vis, axis=0).tolist(),
                "fs": (np.sum(d_vis * vis, axis=1) @ meta).tolist(),
            },
            mean_losses=mean_losses,
            s_clamped=s_clamped,
        )
    return mean_losses


def run_training_epochs(
    model: MultiTaskCellCriticV2Model,
    base_model: MultiTaskCellCriticV2Model,
    samples: Sequence[PreparedSample],
    *,
    epochs: int,
    pos_w: float,
    neg_w: float,
    focal_gamma: float,
    lr: float,
    l2_sp_alpha: float,
) -> tuple[float, float, float]:
    """Run deterministic FiLM + Kendall-Gal-Cipolla epochs (NumPy fast path if available)."""
    res = _try_run_numpy_epochs(
        model,
        base_model,
        samples,
        epochs=epochs,
        pos_w=pos_w,
        neg_w=neg_w,
        focal_gamma=focal_gamma,
        lr=lr,
        l2_sp_alpha=l2_sp_alpha,
    )
    if res is not None:
        return res
    mean_losses = (0.0, 0.0, 0.0)
    for _ in range(max(1, epochs)):
        mean_losses = _step_epoch_python(
            model,
            base_model,
            samples,
            pos_w=pos_w,
            neg_w=neg_w,
            focal_gamma=focal_gamma,
            lr=lr,
            l2_sp_alpha=l2_sp_alpha,
        )
    return mean_losses


def polish_head_a(
    model: MultiTaskCellCriticV2Model,
    base_model: MultiTaskCellCriticV2Model,
    feats: Sequence[list[float]],
    labels: Sequence[int],
    *,
    steps: int = 35,
    lr: float = 0.15,
    l2_sp_alpha: float = 1e-3,
) -> None:
    d, n = len(model.w_a), float(len(feats))
    for _ in range(max(0, steps)):
        g_wa, g_ba = [0.0] * d, 0.0
        for feat, y_err in zip(feats, labels, strict=False):
            err_a = sigmoid(model.b_a + sum(w * x for w, x in zip(model.w_a, feat, strict=False))) - float(y_err)
            for j in range(d):
                g_wa[j] += err_a * feat[j]
            g_ba += err_a
        for j in range(d):
            model.w_a[j] -= lr * ((g_wa[j] / n) + l2_sp_alpha * (model.w_a[j] - base_model.w_a[j]))
        model.b_a -= lr * (g_ba / n)
