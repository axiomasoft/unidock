"""Exact Decimal loss matrix, Hoeffding-Bentkus, Clopper-Pearson, WSR bounds, and sample power."""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
import math

LOSS_MATRIX_DECIMAL: dict[str, Decimal] = {
    "exact": Decimal("0.00"),
    "cosmetic": Decimal("0.05"),
    "descriptive_typo": Decimal("0.30"),
    "critical_error": Decimal("1.00"),
}
_QUANT6 = Decimal("0.000001")


def _dec(val: Decimal | str | int | float) -> Decimal:
    if isinstance(val, Decimal):
        if not val.is_finite():
            raise ValueError("non_finite_decimal")
        return val
    if isinstance(val, bool):
        raise ValueError("bool_not_decimal")
    if isinstance(val, float) and not math.isfinite(val):
        raise ValueError("non_finite_float")
    return Decimal(str(val))


def _ceil6(val: Decimal) -> Decimal:
    return val.quantize(_QUANT6, rounding=ROUND_CEILING)


def _floor6(val: Decimal) -> Decimal:
    return val.quantize(_QUANT6, rounding=ROUND_FLOOR)


def _parse_numeric_decimal(text: str | None) -> Decimal | None:
    if text is None:
        return None
    s = str(text).strip().replace("\u00a0", "").replace(" ", "").replace("−", "-").replace(",", ".")
    if not s:
        return None
    try:
        d = Decimal(s)
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


def cell_loss_decimal(
    predicted: str | Decimal | None,
    truth: str | Decimal | None,
    *,
    criticality: str = "critical_numeric",
    arithmetic_mismatch: bool = False,
    predicted_state: str | None = None,
    truth_state: str | None = None,
    predicted_unit: str | None = None,
    truth_unit: str | None = None,
) -> Decimal:
    """Domain-neutral exact Decimal loss matrix strictly separating 0/""/absent/gap."""
    if arithmetic_mismatch:
        return LOSS_MATRIX_DECIMAL["critical_error"]
    if predicted_state is not None or truth_state is not None:
        if predicted_state != truth_state:
            return LOSS_MATRIX_DECIMAL["critical_error"]
        if truth_state in ("empty", "absent", "gap"):
            return LOSS_MATRIX_DECIMAL["exact"]
    if predicted_unit != truth_unit:
        return LOSS_MATRIX_DECIMAL["critical_error"]
    if criticality == "critical_numeric":
        p_dec = predicted if isinstance(predicted, Decimal) else _parse_numeric_decimal(predicted)
        t_dec = truth if isinstance(truth, Decimal) else _parse_numeric_decimal(truth)
        if p_dec is None or t_dec is None:
            return LOSS_MATRIX_DECIMAL["exact"] if (predicted is None and truth is None) else LOSS_MATRIX_DECIMAL["critical_error"]
        return LOSS_MATRIX_DECIMAL["exact"] if p_dec == t_dec else LOSS_MATRIX_DECIMAL["critical_error"]
    p_str = "" if predicted is None else str(predicted)
    t_str = "" if truth is None else str(truth)
    if p_str == t_str:
        return LOSS_MATRIX_DECIMAL["exact"]
    if " ".join(p_str.split()) == " ".join(t_str.split()):
        return LOSS_MATRIX_DECIMAL["cosmetic"]
    return LOSS_MATRIX_DECIMAL["descriptive_typo"]


def _betacf(x: float, a: float, b: float) -> float:
    max_iter, eps, fpmin = 200, 3.0e-12, 1.0e-30
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 / (fpmin if abs(1.0 - qab * x / qap) < fpmin else (1.0 - qab * x / qap))
    h = d
    for m in range(1, max_iter + 1):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 / (fpmin if abs(1.0 + aa * d) < fpmin else (1.0 + aa * d))
        c = fpmin if abs(1.0 + aa / c) < fpmin else (1.0 + aa / c)
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 / (fpmin if abs(1.0 + aa * d) < fpmin else (1.0 + aa * d))
        c = fpmin if abs(1.0 + aa / c) < fpmin else (1.0 + aa / c)
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < eps:
            break
    return h


def incomplete_beta(x: float, a: float, b: float) -> float:
    """Regularized incomplete beta function I_x(a, b) in pure stdlib."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    ln_bt = math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log(1.0 - x)
    bt = math.exp(ln_bt)
    if x < (a + 1.0) / (a + b + 2.0):
        return bt * _betacf(x, a, b) / a
    return 1.0 - bt * _betacf(1.0 - x, b, a) / b


def _kl_bern(p: float, q: float) -> float:
    if p <= 0.0:
        return -math.log(max(1e-300, 1.0 - q))
    if p >= 1.0:
        return -math.log(max(1e-300, q))
    if q <= 0.0 or q >= 1.0:
        return math.inf
    return p * math.log(p / q) + (1.0 - p) * math.log((1.0 - p) / (1.0 - q))


def _binom_cdf(k: int, n: int, p: float) -> float:
    if k < 0:
        return 0.0
    if k >= n:
        return 1.0
    if p <= 0.0:
        return 1.0
    if p >= 1.0:
        return 0.0
    return incomplete_beta(1.0 - p, float(n - k), float(k + 1))


def hb_p_value(losses: Sequence[Decimal | float], alpha: float, bound: float = 1.0) -> float:
    """Hoeffding-Bentkus p-value for H0: E[L] >= alpha (strictly conservative)."""
    n = len(losses)
    if n == 0:
        return 1.0
    mean_norm = sum(max(0.0, min(bound, float(x))) for x in losses) / (n * bound)
    q = max(0.0, min(1.0, alpha / bound))
    if mean_norm >= q:
        return 1.0
    p_hoeff = math.exp(-n * _kl_bern(mean_norm, q))
    p_bentkus = math.e * _binom_cdf(int(math.ceil(n * mean_norm)), n, q)
    return min(1.0, min(p_hoeff, p_bentkus))


def clopper_pearson_ucb(k: int, n: int, delta: float) -> Decimal:
    """Exact one-sided upper Clopper-Pearson bound rounded conservatively upward."""
    if n <= 0 or k < 0 or k > n:
        raise ValueError("invalid_binomial_params")
    if not 0.0 < delta < 1.0:
        raise ValueError("invalid_delta")
    if k == n:
        return Decimal("1.000000")
    lo, hi, target = 0.0, 1.0, 1.0 - delta
    a, b = float(k + 1), float(n - k)
    for _ in range(96):
        mid = 0.5 * (lo + hi)
        if incomplete_beta(mid, a, b) < target:
            lo = mid
        else:
            hi = mid
        if hi - lo < 1e-12:
            break
    return min(Decimal("1.000000"), _ceil6(Decimal(str(hi))))


def hoeffding_bentkus_ucb(losses: Sequence[Decimal | float], delta: float, bound: Decimal | float = Decimal("1.0")) -> Decimal:
    """Invert Hoeffding-Bentkus p-value to return a conservative UCB in [0, bound]."""
    b = _dec(bound)
    if b <= Decimal("0"):
        raise ValueError("invalid_bound")
    if not 0.0 < delta < 1.0:
        raise ValueError("invalid_delta")
    n = len(losses)
    if n == 0:
        return _ceil6(b)
    bf = float(b)
    lo = min(bf, sum(max(0.0, min(bf, float(x))) for x in losses) / n)
    hi = bf
    if hb_p_value(losses, hi, bf) > delta:
        return _ceil6(b)
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        if hb_p_value(losses, mid, bf) <= delta:
            hi = mid
        else:
            lo = mid
        if hi - lo < 1e-11:
            break
    return min(_ceil6(b), _ceil6(Decimal(str(hi))))


def wsr_ucb(losses: Sequence[Decimal | float], delta: float, bound: Decimal | float = Decimal("1.0")) -> Decimal:
    """Waudby-Smith-Ramdas predictable betting martingale UCB for bounded losses."""
    b = _dec(bound)
    if not losses:
        return _ceil6(b)
    bf = float(b)
    xs = [max(0.0, min(1.0, float(x) / bf)) for x in losses]
    n = len(xs)
    mu_hat = sum(xs) / n
    lambdas: list[float] = []
    run_sum, run_sq = 0.5, 0.25
    for t, x in enumerate(xs, 1):
        m_prev = run_sum / t
        v_prev = max(1e-6, run_sq / (t + 1))
        lambdas.append(min(0.95, math.sqrt(max(0.0, 2.0 * math.log(1.0 / delta) / (n * v_prev)))))
        run_sum += x
        run_sq += (x - m_prev) ** 2

    def _rejects(mu: float) -> bool:
        if mu >= 1.0:
            return True
        if mu <= 0.0:
            return False
        log_k = 0.0
        for x, lam in zip(xs, lambdas):
            # Strict positivity 1 - cap * (x - mu) > 0 for all x in [0, 1] requires cap < 1 / (1 - mu).
            cap = min(lam, 0.99 / max(1.0 - mu, 1e-6))
            factor = 1.0 - cap * (x - mu)
            if factor <= 0.0:
                return False
            log_k += math.log(factor)
        return log_k >= math.log(1.0 / delta)

    lo, hi = mu_hat, 1.0
    if not _rejects(hi):
        return _ceil6(b)
    for _ in range(70):
        mid = 0.5 * (lo + hi)
        if _rejects(mid):
            hi = mid
        else:
            lo = mid
        if hi - lo < 1e-10:
            break
    return min(_ceil6(b), _ceil6(Decimal(str(hi)) * b))


def min_families_for_crc(alpha: Decimal | float, *, bound: Decimal | float = Decimal("1.0"), assumed_risk: Decimal | float = Decimal("0.0")) -> int:
    """Exact minimum families F so (F * assumed_risk + bound) <= alpha * (F + 1)."""
    a, b, r = _dec(alpha), _dec(bound), _dec(assumed_risk)
    if not (Decimal("0") < a < Decimal("1")) or b <= Decimal("0") or r >= a:
        raise ValueError("invalid_crc_power_params")
    return max(1, int(((b - a) / (a - r)).to_integral_value(rounding=ROUND_CEILING)))


def min_families_for_ltt(alpha: Decimal | float, *, delta: Decimal | float = Decimal("0.05"), strata_count: int = 1) -> int:
    """Exact minimum families F for Cluster-LTT under Bonferroni δ/S at zero errors."""
    a, d = float(_dec(alpha)), float(_dec(delta))
    if not (0.0 < a < 1.0) or not (0.0 < d < 1.0) or strata_count < 1:
        raise ValueError("invalid_ltt_power_params")
    return max(1, int(math.ceil(math.log(d / float(strata_count)) / math.log(1.0 - a))))
