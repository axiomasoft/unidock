"""Exact Clopper-Pearson intervals and Needleman-Wunsch aligned F1 (pure stdlib)."""

from __future__ import annotations

import math
from typing import Any, Callable, Sequence


def _betacf(x: float, a: float, b: float) -> float:
    """Modified Lentz continued fraction for incomplete beta."""
    max_iter = 200
    eps = 3.0e-12
    fpmin = 1.0e-30
    qab = a + b
    qap = a + 1.0
    qam = a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < fpmin:
        d = fpmin
    d = 1.0 / d
    h = d
    for m in range(1, max_iter + 1):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < eps:
            break
    return h


def regularized_incomplete_beta(x: float, a: float, b: float) -> float:
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    ln_bt = (
        math.lgamma(a + b)
        - math.lgamma(a)
        - math.lgamma(b)
        + a * math.log(x)
        + b * math.log(1.0 - x)
    )
    bt = math.exp(ln_bt)
    if x < (a + 1.0) / (a + b + 2.0):
        return bt * _betacf(x, a, b) / a
    return 1.0 - bt * _betacf(1.0 - x, b, a) / b


def _beta_ppf(q: float, a: float, b: float) -> float:
    """Invert regularized incomplete beta I_x(a, b) == q via bisection."""
    if q <= 0.0:
        return 0.0
    if q >= 1.0:
        return 1.0
    lo, hi = 0.0, 1.0
    for _ in range(100):
        mid = 0.5 * (lo + hi)
        if regularized_incomplete_beta(mid, a, b) < q:
            lo = mid
        else:
            hi = mid
        if hi - lo < 1.0e-12:
            break
    return 0.5 * (lo + hi)


def clopper_pearson_ci(k: int, n: int, alpha: float = 0.05) -> dict[str, Any]:
    """Exact two-sided and one-sided upper Clopper-Pearson confidence intervals."""
    if n <= 0 or k < 0 or k > n:
        raise ValueError(f"invalid binomial parameters k={k}, n={n}")
    if not (0.0 < alpha < 1.0):
        raise ValueError(f"invalid alpha={alpha}")

    lower = 0.0 if k == 0 else _beta_ppf(alpha / 2.0, float(k), float(n - k + 1))
    upper = 1.0 if k == n else _beta_ppf(1.0 - alpha / 2.0, float(k + 1), float(n - k))
    one_sided_upper = 1.0 if k == n else _beta_ppf(1.0 - alpha, float(k + 1), float(n - k))
    return {
        "k": k,
        "n": n,
        "alpha": alpha,
        "rate": round(k / n, 6),
        "lower_two_sided": round(lower, 6),
        "upper_two_sided": round(upper, 6),
        "upper_one_sided": round(one_sided_upper, 6),
    }


def needleman_wunsch_aligned_f1(
    gold_seq: Sequence[Any],
    pred_seq: Sequence[Any],
    eq_fn: Callable[[Any, Any], bool] | None = None,
    match_score: int = 2,
    mismatch_score: int = -1,
    gap_penalty: int = -1,
) -> dict[str, Any]:
    """Deterministic global Needleman-Wunsch alignment producing TP/FP/FN/F1."""
    if eq_fn is None:
        eq_fn = lambda a, b: a == b  # noqa: E731
    m, n = len(gold_seq), len(pred_seq)
    if m == 0 and n == 0:
        return {
            "tp": 0,
            "fp": 0,
            "fn": 0,
            "precision": None,
            "recall": None,
            "f1": None,
            "empty_exact": True,
            "aligned_pairs": [],
        }

    dp = [[0] * (n + 1) for _ in range(m + 1)]
    for i in range(1, m + 1):
        dp[i][0] = i * gap_penalty
    for j in range(1, n + 1):
        dp[0][j] = j * gap_penalty

    for i in range(1, m + 1):
        gi = gold_seq[i - 1]
        for j in range(1, n + 1):
            pj = pred_seq[j - 1]
            diag = dp[i - 1][j - 1] + (match_score if eq_fn(gi, pj) else mismatch_score)
            up = dp[i - 1][j] + gap_penalty
            left = dp[i][j - 1] + gap_penalty
            dp[i][j] = max(diag, up, left)

    # Deterministic traceback: prefer diagonal on ties, then up, then left
    i, j = m, n
    aligned_rev: list[tuple[int | None, int | None, str]] = []
    tp = fp = fn = 0
    while i > 0 or j > 0:
        if i > 0 and j > 0:
            matched = eq_fn(gold_seq[i - 1], pred_seq[j - 1])
            step = match_score if matched else mismatch_score
            if dp[i][j] == dp[i - 1][j - 1] + step:
                if matched:
                    tp += 1
                    aligned_rev.append((i - 1, j - 1, "match"))
                else:
                    fp += 1
                    fn += 1
                    aligned_rev.append((i - 1, j - 1, "substitute"))
                i -= 1
                j -= 1
                continue
        if i > 0 and dp[i][j] == dp[i - 1][j] + gap_penalty:
            fn += 1
            aligned_rev.append((i - 1, None, "delete"))
            i -= 1
        else:
            fp += 1
            aligned_rev.append((None, j - 1, "insert"))
            j -= 1

    aligned_rev.reverse()
    precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
    recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
    f1 = (2.0 * tp) / (2.0 * tp + fp + fn) if (2 * tp + fp + fn) > 0 else 0.0
    return {
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "precision": round(precision, 6),
        "recall": round(recall, 6),
        "f1": round(f1, 6),
        "empty_exact": False,
        "aligned_pairs": aligned_rev,
    }
