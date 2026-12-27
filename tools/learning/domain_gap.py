"""Domain Gap Gate on `development`: DINOv2-small/visual KID, RBF MMD^2, and C2ST AUROC."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import math
import random
from typing import Any

from PIL import Image

from adapters.ocr.engines.critic_v2 import compute_auroc

from .io_utils import sigmoid as _sigmoid
from .offload import validate_training_cohort

PASS_C2ST_THRESHOLD = 0.75
FAIL_C2ST_THRESHOLD = 0.95


def extract_visual_embedding(
    image: Image.Image,
    *,
    dinov2_session: Callable[[Image.Image], Sequence[float]] | None = None,
) -> tuple[list[float], str]:
    """Extract normalized embedding via `DINOv2-small` if provided, else 32-dim pure-Python descriptor."""
    if dinov2_session is not None:
        raw = [float(v) for v in dinov2_session(image)]
        if not raw or not all(math.isfinite(v) for v in raw):
            raise ValueError("invalid_dinov2_embedding")
        return raw, "dinov2_small"

    # Deterministic 32-dim RGB+luminance+gradient descriptor over 4x2 spatial grid (pure Pillow).
    thumb = image.convert("RGB").resize((16, 8), Image.Resampling.BILINEAR)
    px = list(thumb.getdata())
    desc: list[float] = []
    for by in range(2):
        for bx in range(4):
            r_sum = g_sum = b_sum = grad_sum = 0.0
            cnt = 0
            for dy in range(4):
                row = by * 4 + dy
                for dx in range(4):
                    col = bx * 4 + dx
                    r, g, b = px[row * 16 + col]
                    r_sum += r / 255.0
                    g_sum += g / 255.0
                    b_sum += b / 255.0
                    if col + 1 < 16:
                        rn, gn, bn = px[row * 16 + col + 1]
                        l1 = 0.299 * r + 0.587 * g + 0.114 * b
                        l2 = 0.299 * rn + 0.587 * gn + 0.114 * bn
                        grad_sum += abs(l2 - l1) / 255.0
                    cnt += 1
            desc.extend([r_sum / cnt, g_sum / cnt, b_sum / cnt, grad_sum / cnt])
    return desc, "visual_descriptor_32d"


def _dot(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def _sq_dist(a: Sequence[float], b: Sequence[float]) -> float:
    return sum((x - y) * (x - y) for x, y in zip(a, b))


def compute_polynomial_kid(
    emb_syn: Sequence[Sequence[float]],
    emb_real: Sequence[Sequence[float]],
    *,
    degree: int = 3,
    coef0: float = 1.0,
) -> float:
    """Unbiased polynomial-kernel KID (Kernel Inception Distance)."""
    m, n = len(emb_syn), len(emb_real)
    if m < 2 or n < 2:
        raise ValueError("kid_requires_at_least_2_samples_per_set")
    d = float(len(emb_syn[0]))
    try:
        import numpy as np  # type: ignore[import-not-found]

        x = np.asarray(emb_syn, dtype=np.float64)
        y = np.asarray(emb_real, dtype=np.float64)
        kxx = ((x @ x.T) / d + coef0) ** degree
        kyy = ((y @ y.T) / d + coef0) ** degree
        kxy = ((x @ y.T) / d + coef0) ** degree
        t_xx = float(kxx.sum() - np.trace(kxx)) / (m * (m - 1))
        t_yy = float(kyy.sum() - np.trace(kyy)) / (n * (n - 1))
        t_xy = float(kxy.sum()) / (m * n)
        return round(t_xx + t_yy - 2.0 * t_xy, 8)
    except ImportError:
        pass

    def _k(a: Sequence[float], b: Sequence[float]) -> float:
        return ((_dot(a, b) / d) + coef0) ** degree

    k_xx = 2.0 * sum(_k(emb_syn[i], emb_syn[j]) for i in range(m) for j in range(i + 1, m)) / (m * (m - 1))
    k_yy = 2.0 * sum(_k(emb_real[i], emb_real[j]) for i in range(n) for j in range(i + 1, n)) / (n * (n - 1))
    k_xy = sum(_k(a, b) for a in emb_syn for b in emb_real) / (m * n)
    return round(k_xx + k_yy - 2.0 * k_xy, 8)


def compute_rbf_mmd(
    emb_syn: Sequence[Sequence[float]],
    emb_real: Sequence[Sequence[float]],
    *,
    gamma: float | None = None,
) -> float:
    """Unbiased RBF-kernel MMD^2 between synthetic and real embeddings."""
    m, n = len(emb_syn), len(emb_real)
    if m < 2 or n < 2:
        raise ValueError("mmd_requires_at_least_2_samples_per_set")
    g = float(gamma) if gamma is not None else (1.0 / max(1.0, float(len(emb_syn[0]))))
    try:
        import numpy as np  # type: ignore[import-not-found]

        x = np.asarray(emb_syn, dtype=np.float64)
        y = np.asarray(emb_real, dtype=np.float64)
        nx = np.sum(x * x, axis=1)
        ny = np.sum(y * y, axis=1)
        dxx = np.maximum(0.0, nx[:, None] + nx[None, :] - 2.0 * (x @ x.T))
        dyy = np.maximum(0.0, ny[:, None] + ny[None, :] - 2.0 * (y @ y.T))
        dxy = np.maximum(0.0, nx[:, None] + ny[None, :] - 2.0 * (x @ y.T))
        kxx = np.exp(-g * dxx)
        kyy = np.exp(-g * dyy)
        kxy = np.exp(-g * dxy)
        t_xx = float(kxx.sum() - np.trace(kxx)) / (m * (m - 1))
        t_yy = float(kyy.sum() - np.trace(kyy)) / (n * (n - 1))
        t_xy = float(kxy.sum()) / (m * n)
        return round(t_xx + t_yy - 2.0 * t_xy, 8)
    except ImportError:
        pass

    def _k(a: Sequence[float], b: Sequence[float]) -> float:
        return math.exp(-g * _sq_dist(a, b))

    k_xx = 2.0 * sum(_k(emb_syn[i], emb_syn[j]) for i in range(m) for j in range(i + 1, m)) / (m * (m - 1))
    k_yy = 2.0 * sum(_k(emb_real[i], emb_real[j]) for i in range(n) for j in range(i + 1, n)) / (n * (n - 1))
    k_xy = sum(_k(a, b) for a in emb_syn for b in emb_real) / (m * n)
    return round(k_xx + k_yy - 2.0 * k_xy, 8)


def compute_c2st_auroc(
    emb_syn: Sequence[Sequence[float]],
    emb_real: Sequence[Sequence[float]],
    *,
    n_folds: int = 5,
    epochs: int = 80,
    lr: float = 0.5,
    l2: float = 1e-2,
    seed: int = 20261224,
) -> float:
    """Stratified k-fold logistic regression Classifier Two-Sample Test (C2ST) AUROC."""
    if len(emb_syn) < 2 or len(emb_real) < 2:
        raise ValueError("c2st_requires_at_least_2_samples_per_set")
    rng = random.Random(seed)
    idx_0 = [list(v) for v in emb_syn]
    idx_1 = [list(v) for v in emb_real]
    rng.shuffle(idx_0)
    rng.shuffle(idx_1)
    k = max(2, min(n_folds, len(idx_0), len(idx_1)))
    d = len(idx_0[0])

    data: list[tuple[list[float], int, int]] = []
    for i, x in enumerate(idx_0):
        data.append((x, 0, i % k))
    for i, x in enumerate(idx_1):
        data.append((x, 1, i % k))

    oof_scores: list[float] = []
    oof_labels: list[int] = []
    for fold in range(k):
        train_set = [(x, y) for x, y, f in data if f != fold]
        test_set = [(x, y) for x, y, f in data if f == fold]
        if not test_set or not train_set:
            continue
        # Feature standardization fitted strictly on the training fold.
        means = [sum(x[j] for x, _ in train_set) / len(train_set) for j in range(d)]
        stds = [
            math.sqrt(sum((x[j] - means[j]) ** 2 for x, _ in train_set) / len(train_set)) or 1.0
            for j in range(d)
        ]
        norm_train = [([(x[j] - means[j]) / stds[j] for j in range(d)], y) for x, y in train_set]
        weights = [0.0] * d
        bias = 0.0
        n_tr = float(len(norm_train))
        for _ in range(epochs):
            gw = [0.0] * d
            gb = 0.0
            for x, y in norm_train:
                err = _sigmoid(bias + _dot(weights, x)) - y
                for j in range(d):
                    gw[j] += err * x[j]
                gb += err
            for j in range(d):
                weights[j] -= lr * ((gw[j] / n_tr) + l2 * weights[j])
            bias -= lr * (gb / n_tr)
        for x, y in test_set:
            xn = [(x[j] - means[j]) / stds[j] for j in range(d)]
            oof_scores.append(_sigmoid(bias + _dot(weights, xn)))
            oof_labels.append(y)
    return round(compute_auroc(oof_scores, oof_labels), 6)


@dataclass(frozen=True)
class DomainGapReport:
    status: str  # "PASS" | "WARN" | "FAIL"
    passed: bool
    kid: float
    mmd2: float
    c2st_auroc: float
    n_synthetic: int
    n_real: int
    embedder: str
    pass_threshold: float
    fail_threshold: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "passed": self.passed,
            "kid": self.kid,
            "mmd2": self.mmd2,
            "c2st_auroc": self.c2st_auroc,
            "n_synthetic": self.n_synthetic,
            "n_real": self.n_real,
            "embedder": self.embedder,
            "pass_threshold": self.pass_threshold,
            "fail_threshold": self.fail_threshold,
        }


def evaluate_domain_gap_gate(
    synthetic_images: Sequence[Image.Image],
    dev_images: Sequence[Image.Image],
    dev_origins: Sequence[Mapping[str, Any]],
    *,
    dinov2_session: Callable[[Image.Image], Sequence[float]] | None = None,
    pass_threshold: float = PASS_C2ST_THRESHOLD,
    fail_threshold: float = FAIL_C2ST_THRESHOLD,
) -> DomainGapReport:
    """Gate synthetic data against `development` cohort via KID, MMD^2, and C2ST AUROC."""
    validate_training_cohort(dev_origins)
    syn_embs: list[list[float]] = []
    real_embs: list[list[float]] = []
    embedder = "visual_descriptor_32d"
    for im in synthetic_images:
        vec, embedder = extract_visual_embedding(im, dinov2_session=dinov2_session)
        syn_embs.append(vec)
    for im in dev_images:
        vec, embedder = extract_visual_embedding(im, dinov2_session=dinov2_session)
        real_embs.append(vec)

    kid = compute_polynomial_kid(syn_embs, real_embs)
    mmd2 = compute_rbf_mmd(syn_embs, real_embs)
    auroc = compute_c2st_auroc(syn_embs, real_embs)

    if auroc < pass_threshold:
        status, passed = "PASS", True
    elif auroc > fail_threshold:
        status, passed = "FAIL", False
    else:
        status, passed = "WARN", False

    return DomainGapReport(
        status=status,
        passed=passed,
        kid=kid,
        mmd2=mmd2,
        c2st_auroc=auroc,
        n_synthetic=len(syn_embs),
        n_real=len(real_embs),
        embedder=embedder,
        pass_threshold=pass_threshold,
        fail_threshold=fail_threshold,
    )
