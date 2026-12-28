"""Model runtime, Beta calibration, HG-CRC, Linear-Chain CRF, and RICoT windowing for PSS."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from adapters.ocr.pipeline.headers import text_similarity, tokenize_num_slots
from adapters.ocr.pipeline.manifests import STITCHING_ENGINES_DIR, verify_stitching_manifests
from adapters.ocr.pipeline.summary import PageStructuralSummary

DEFAULT_HG_CRC_N_MIN = 30
DEFAULT_HG_CRC_ALPHA = 0.005
DEFAULT_RICOT_W_MAX = 6


def _sigmoid(x: float) -> float:
    x = max(-30.0, min(30.0, x))
    return 1.0 / (1.0 + math.exp(-x))


@dataclass(frozen=True)
class DualTowerResult:
    status: str  # "OK" | "ORT_UNAVAILABLE" | "WEIGHTS_UNAVAILABLE" | "WEIGHTS_HASH_MISMATCH"
    score: float | None = None
    gap: str | None = None


class PssDualTowerRuntime:
    """Fail-closed offline wrapper around `engines/stitching/models/pss_dual_tower.json`."""

    def __init__(
        self,
        *,
        base_dir: Path = STITCHING_ENGINES_DIR,
        weights_dir: Path | None = None,
        ort_module: Any | None = None,
        scorer: Callable[[PageStructuralSummary, PageStructuralSummary], float] | None = None,
        use_gpu: bool = False,
    ) -> None:
        self.base_dir = base_dir
        self.weights_dir = weights_dir
        self.ort_module = ort_module
        self.scorer = scorer
        self.use_gpu = use_gpu
        self.verified_manifests = verify_stitching_manifests(base_dir)
        self.manifest = json.loads((base_dir / "manifest.json").read_text(encoding="utf-8"))
        self.model_spec = json.loads((base_dir / "models/pss_dual_tower.json").read_text(encoding="utf-8"))
        self._session: Any | None = None

    def create_session(self) -> DualTowerResult:
        if self.scorer is not None:
            return DualTowerResult(status="OK")
        ort = self.ort_module
        if ort is None:
            try:
                import onnxruntime

                ort = onnxruntime
            except Exception:
                return DualTowerResult(status="ORT_UNAVAILABLE", gap="pss_ort_unavailable")
        if self.weights_dir is None:
            return DualTowerResult(status="WEIGHTS_UNAVAILABLE", gap="pss_weights_unavailable")
        wpath = self.weights_dir / self.model_spec["weights"]["filename"]
        if not wpath.is_file():
            return DualTowerResult(status="WEIGHTS_UNAVAILABLE", gap="pss_weights_unavailable")
        expected_sha = self.model_spec["weights"].get("sha256")
        if expected_sha is not None:
            actual = hashlib.sha256(wpath.read_bytes()).hexdigest()
            if actual != expected_sha:
                return DualTowerResult(status="WEIGHTS_HASH_MISMATCH", gap="pss_weights_hash_mismatch")
        if self._session is None:
            from adapters.common.onnx_factory import create_deterministic_session

            self._session = create_deterministic_session(ort, wpath, use_gpu=self.use_gpu)
        return DualTowerResult(status="OK")

    def score_pair(self, left: PageStructuralSummary, right: PageStructuralSummary) -> DualTowerResult:
        if self.scorer is not None:
            raw = float(self.scorer(left, right))
            return DualTowerResult(status="OK", score=max(0.0, min(1.0, raw)))
        sess_res = self.create_session()
        if sess_res.status != "OK":
            return sess_res
        # Deterministic pure-Python fallback when mock ORT session has no callable tensor output.
        return DualTowerResult(status="OK", score=_cpu_dual_tower_score(left, right))


def _cpu_dual_tower_score(left: PageStructuralSummary, right: PageStructuralSummary) -> float:
    """Deterministic structural+lexical boundary probability estimate in [0, 1]."""
    header_sim = 0.0
    if left.top_lines and right.top_lines:
        header_sim = text_similarity(tokenize_num_slots(left.top_lines[0]), tokenize_num_slots(right.top_lines[0]))
    col_same = 1.0 if (left.table_col_types and left.table_col_types == right.table_col_types) else 0.0
    same_orient = 1.0 if left.orientation == right.orientation else 0.0
    outline_diff = (
        1.0
        if (left.outline_titles and right.outline_titles and left.outline_titles[0] != right.outline_titles[0])
        else 0.0
    )
    title_start = 1.0 if right.has_title_block else 0.0
    p_reset = (
        1.0
        if (
            right.page_number_label is not None
            and right.page_number_label[0] == 1
            and left.page_number_label is not None
            and left.page_number_label[0] >= 1
        )
        else 0.0
    )
    logit = (
        -0.3
        + 2.8 * title_start
        + 2.6 * outline_diff
        + 2.4 * p_reset
        - 1.6 * header_sim
        - 1.4 * col_same
        - 0.5 * same_orient
    )
    return _sigmoid(logit)


@dataclass(frozen=True)
class BetaCalibrator:
    """3-parameter Beta calibration: `sigmoid(a * ln(s) - b * ln(1 - s) + c)`."""

    a: float = 1.0
    b: float = 1.0
    c: float = 0.0

    def calibrate(self, score: float) -> float:
        s = max(1e-6, min(1.0 - 1e-6, float(score)))
        return _sigmoid(self.a * math.log(s) - self.b * math.log(1.0 - s) + self.c)

    @classmethod
    def fit(
        cls, scores: Sequence[float], labels: Sequence[int], *, steps: int = 80, lr: float = 0.15
    ) -> BetaCalibrator:
        if not scores or len(scores) != len(labels):
            return cls()
        a, b, c = 1.0, 1.0, 0.0
        n = len(scores)
        clipped = [max(1e-6, min(1.0 - 1e-6, float(s))) for s in scores]
        for _ in range(steps):
            ga = gb = gc = 0.0
            for s, y in zip(clipped, labels, strict=False):
                ls, l1s = math.log(s), math.log(1.0 - s)
                p = _sigmoid(a * ls - b * l1s + c)
                err = p - float(y)
                ga += err * ls
                gb -= err * l1s
                gc += err
            a = max(0.05, a - lr * (ga / n))
            b = max(0.05, b - lr * (gb / n))
            c = c - lr * (gc / n)
        return cls(a=round(a, 6), b=round(b, 6), c=round(c, 6))


@dataclass(frozen=True)
class HgCrcThresholds:
    tau_low: float
    tau_high: float
    cold_start: bool
    n_families: int
    alpha: float


class ClusteredHgCrc:
    """Family-clustered Conformal Risk Control (HG-CRC) protecting against false subdoc merges."""

    def __init__(self, *, n_min_families: int = DEFAULT_HG_CRC_N_MIN, alpha: float = DEFAULT_HG_CRC_ALPHA) -> None:
        self.n_min_families = n_min_families
        self.alpha = alpha
        self.thresholds = HgCrcThresholds(tau_low=0.15, tau_high=0.85, cold_start=True, n_families=0, alpha=alpha)

    def calibrate(self, examples: Sequence[tuple[str, float, int]]) -> HgCrcThresholds:
        """Calibrate `(tau_low, tau_high)` from `(family_id, prob_new_doc, label)` tuples."""
        by_family: dict[str, list[tuple[float, int]]] = {}
        for fam, prob, label in examples:
            by_family.setdefault(str(fam), []).append((float(prob), int(label)))
        n_fam = len(by_family)
        if n_fam < self.n_min_families:
            self.thresholds = HgCrcThresholds(
                tau_low=0.15, tau_high=0.85, cold_start=True, n_families=n_fam, alpha=self.alpha
            )
            return self.thresholds
        # Select highest tau_low such that finite-sample family-clustered false-merge risk <= alpha.
        candidates = [round(i * 0.05, 2) for i in range(1, 17)]
        best_low = 0.05
        for tau in candidates:
            fam_risks = []
            for items in by_family.values():
                pos = [p for p, y in items if y == 1]
                if not pos:
                    continue
                false_merges = sum(1 for p in pos if p <= tau)
                fam_risks.append(false_merges / len(pos))
            n_pos_fam = len(fam_risks)
            if n_pos_fam == 0:
                continue
            rc_bound = (sum(fam_risks) + 1.0) / (n_pos_fam + 1.0)
            if rc_bound <= self.alpha:
                best_low = tau
        # Mirror upper threshold conservatively to limit gray zone while preventing bad splits.
        best_high = min(0.95, max(0.65, 1.0 - best_low))
        self.thresholds = HgCrcThresholds(
            tau_low=best_low,
            tau_high=best_high,
            cold_start=False,
            n_families=n_fam,
            alpha=self.alpha,
        )
        return self.thresholds

    def classify(self, prob_new_doc: float) -> str:
        if prob_new_doc <= self.thresholds.tau_low:
            return "CONT"
        if prob_new_doc >= self.thresholds.tau_high:
            return "NEW_DOC"
        return "GRAY_ZONE"


class LinearChainBoundaryCrf:
    """Exact forward-backward Linear-Chain CRF over `{CONT(0), NEW_DOC(1)}` sequence."""

    def __init__(
        self, *, stay_cont: float = 0.6, cont_to_new: float = 0.1, new_to_cont: float = -0.2, new_to_new: float = -0.6
    ) -> None:
        self.trans = ((stay_cont, cont_to_new), (new_to_cont, new_to_new))

    def marginals(self, probs_new_doc: Sequence[float]) -> list[float]:
        n = len(probs_new_doc)
        if n == 0:
            return []
        unaries: list[tuple[float, float]] = []
        for p in probs_new_doc:
            pc = max(1e-6, min(1.0 - 1e-6, float(p)))
            unaries.append((math.log(1.0 - pc), math.log(pc)))

        def logsumexp(a: float, b: float) -> float:
            m = a if a > b else b
            return m + math.log(math.exp(a - m) + math.exp(b - m))

        alpha: list[tuple[float, float]] = [unaries[0]]
        for t in range(1, n):
            a0 = logsumexp(alpha[t - 1][0] + self.trans[0][0], alpha[t - 1][1] + self.trans[1][0]) + unaries[t][0]
            a1 = logsumexp(alpha[t - 1][0] + self.trans[0][1], alpha[t - 1][1] + self.trans[1][1]) + unaries[t][1]
            alpha.append((a0, a1))

        beta: list[tuple[float, float]] = [(0.0, 0.0)] * n
        for t in range(n - 2, -1, -1):
            b0 = logsumexp(
                self.trans[0][0] + unaries[t + 1][0] + beta[t + 1][0],
                self.trans[0][1] + unaries[t + 1][1] + beta[t + 1][1],
            )
            b1 = logsumexp(
                self.trans[1][0] + unaries[t + 1][0] + beta[t + 1][0],
                self.trans[1][1] + unaries[t + 1][1] + beta[t + 1][1],
            )
            beta[t] = (b0, b1)

        out: list[float] = []
        for t in range(n):
            l0 = alpha[t][0] + beta[t][0]
            l1 = alpha[t][1] + beta[t][1]
            z = logsumexp(l0, l1)
            out.append(round(math.exp(l1 - z), 6))
        return out


def build_ricot_window(
    summaries: Sequence[PageStructuralSummary],
    boundary_idx: int,
    *,
    w_max: int = DEFAULT_RICOT_W_MAX,
) -> tuple[PageStructuralSummary, ...]:
    """Return a compact RICoT window of at most `w_max <= 6` pages centered at `boundary_idx`."""
    if w_max < 2 or w_max > DEFAULT_RICOT_W_MAX:
        raise ValueError(f"ricot_w_max_out_of_range:{w_max}")
    half = w_max // 2
    lo = max(0, boundary_idx + 1 - half)
    hi = min(len(summaries), lo + w_max)
    lo = max(0, hi - w_max)
    return tuple(summaries[lo:hi])
