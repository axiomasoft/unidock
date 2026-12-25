"""4-channel Inter-Annotator Agreement (IAA) with cluster bootstrap by family_id.

Channels:
  1. alpha_role     : nominal Krippendorff alpha, lower 95% cluster CI >= 0.800
  2. alpha_decimal  : exact discrete Decimal equality, CI >= 0.900 and raw >= 0.970
  3. gamma_2d_iou   : 2D bbox/polygon IoU agreement, lower 95% cluster CI >= 0.850
  4. alpha_struct   : table structural signature agreement, lower 95% cluster CI >= 0.900
"""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal, InvalidOperation
import math
import random
from typing import Any, Callable, Mapping, Sequence

from adapters.ocr.layout.alignment import box_iou

DEFAULT_THRESHOLDS: dict[str, float] = {
    "alpha_role": 0.800,
    "alpha_decimal": 0.900,
    "alpha_decimal_raw": 0.970,
    "gamma_2d_iou": 0.850,
    "alpha_struct": 0.900,
}


def _normalize_decimal_token(val: Any) -> Decimal | str | None:
    if val is None:
        return None
    if isinstance(val, Decimal):
        return val.normalize()
    s = str(val).strip().replace("\u00a0", "").replace(" ", "").replace(",", ".")
    if not s:
        return ""
    try:
        d = Decimal(s)
        return Decimal("0") if d == Decimal("0") else d.normalize()
    except InvalidOperation:
        return s


def _to_bbox(geom: Any) -> tuple[float, float, float, float] | None:
    if geom is None:
        return None
    if isinstance(geom, Mapping):
        geom = geom.get("polygon_mpt") or geom.get("bbox")
    if not geom:
        return None
    if isinstance(geom[0], (int, float)) and len(geom) == 4:
        x0, y0, x1, y1 = (float(v) for v in geom)
        return (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
    xs = [float(p[0]) for p in geom]
    ys = [float(p[1]) for p in geom]
    return (min(xs), min(ys), max(xs), max(ys))


def _poly_area(poly: Sequence[tuple[float, float]]) -> float:
    n = len(poly)
    if n < 3:
        return 0.0
    s = 0.0
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        s += x1 * y2 - x2 * y1
    return abs(s) * 0.5


def _ensure_ccw(poly: Sequence[tuple[float, float]]) -> list[tuple[float, float]]:
    pts = [(float(p[0]), float(p[1])) for p in poly]
    signed = sum(
        pts[i][0] * pts[(i + 1) % len(pts)][1] - pts[(i + 1) % len(pts)][0] * pts[i][1]
        for i in range(len(pts))
    )
    return list(reversed(pts)) if signed < 0 else pts


def _sutherland_hodgman_clip(
    subject: Sequence[tuple[float, float]],
    clip: Sequence[tuple[float, float]],
) -> list[tuple[float, float]]:
    output = list(subject)
    cp = list(clip)
    for i in range(len(cp)):
        a = cp[i]
        b = cp[(i + 1) % len(cp)]
        inp = output
        output = []
        if not inp:
            break
        s = inp[-1]
        for e in inp:
            cross_e = (b[0] - a[0]) * (e[1] - a[1]) - (b[1] - a[1]) * (e[0] - a[0])
            cross_s = (b[0] - a[0]) * (s[1] - a[1]) - (b[1] - a[1]) * (s[0] - a[0])
            if cross_e >= 0:
                if cross_s < 0:
                    output.append(_line_intersect(s, e, a, b))
                output.append(e)
            elif cross_s >= 0:
                output.append(_line_intersect(s, e, a, b))
            s = e
    return output


def _line_intersect(
    s: tuple[float, float],
    e: tuple[float, float],
    a: tuple[float, float],
    b: tuple[float, float],
) -> tuple[float, float]:
    dc = (a[0] - b[0], a[1] - b[1])
    dp = (s[0] - e[0], s[1] - e[1])
    n1 = a[0] * b[1] - a[1] * b[0]
    n2 = s[0] * e[1] - s[1] * e[0]
    denom = dc[0] * dp[1] - dc[1] * dp[0]
    if abs(denom) < 1e-12:
        return e
    return ((n1 * dp[0] - n2 * dc[0]) / denom, (n1 * dp[1] - n2 * dc[1]) / denom)


def geom_iou(a: Any, b: Any) -> float:
    """Compute IoU between two axis-aligned boxes or convex/near-convex polygons."""
    is_poly_a = isinstance(a, Sequence) and a and isinstance(a[0], Sequence)
    is_poly_b = isinstance(b, Sequence) and b and isinstance(b[0], Sequence)
    if is_poly_a and is_poly_b:
        pa, pb = _ensure_ccw(a), _ensure_ccw(b)
        area_a, area_b = _poly_area(pa), _poly_area(pb)
        if area_a <= 0.0 or area_b <= 0.0:
            return 0.0
        clipped = _sutherland_hodgman_clip(pa, pb)
        inter = _poly_area(clipped)
        union = area_a + area_b - inter
        return max(0.0, min(1.0, inter / union)) if union > 0.0 else 0.0
    ba, bb = _to_bbox(a), _to_bbox(b)
    if ba is None or bb is None:
        return 0.0
    return box_iou(ba, bb)


def _struct_signature(val: Any) -> tuple[int, int, tuple[tuple[int, int, int, int], ...]]:
    if isinstance(val, Mapping):
        rows = int(val.get("rows", 0))
        cols = int(val.get("cols", 0))
        spans = tuple(
            sorted(
                (
                    int(c.get("row", 0)),
                    int(c.get("col", 0)),
                    int(c.get("rowspan", 1)),
                    int(c.get("colspan", 1)),
                )
                for c in val.get("cells", [])
            )
        )
        return (rows, cols, spans)
    if isinstance(val, tuple):
        return val  # type: ignore[return-value]
    return (0, 0, ())


def _krippendorff_alpha_generic(
    units_ratings: Sequence[Sequence[Any]],
    distance_sq: Callable[[Any, Any], float],
) -> tuple[float, float]:
    """Compute Krippendorff alpha and raw exact pairwise agreement rate."""
    valid_units: list[list[Any]] = []
    all_values: list[Any] = []
    raw_pairs = 0
    raw_exact = 0
    for ratings in units_ratings:
        vals = [v for v in ratings if v is not None]
        if len(vals) >= 2:
            valid_units.append(vals)
            all_values.extend(vals)
            for i in range(len(vals)):
                for j in range(i + 1, len(vals)):
                    raw_pairs += 1
                    if distance_sq(vals[i], vals[j]) == 0.0:
                        raw_exact += 1
    total_n = len(all_values)
    if total_n < 2:
        raise ValueError("insufficient_pairable_units")

    do_num = 0.0
    for vals in valid_units:
        m = len(vals)
        pair_sum = 0.0
        for i in range(m):
            for j in range(i + 1, m):
                pair_sum += distance_sq(vals[i], vals[j])
        do_num += (2.0 * pair_sum) / (m - 1)
    d_o = do_num / total_n

    freq: dict[Any, int] = defaultdict(int)
    for v in all_values:
        freq[v] += 1
    keys = list(freq.keys())
    de_num = 0.0
    for i in range(len(keys)):
        for j in range(i + 1, len(keys)):
            ki, kj = keys[i], keys[j]
            de_num += 2.0 * freq[ki] * freq[kj] * distance_sq(ki, kj)
    d_e = de_num / (total_n * (total_n - 1))

    alpha = (1.0 if d_o == 0.0 else 0.0) if d_e == 0.0 else (1.0 - d_o / d_e)
    raw_rate = (raw_exact / raw_pairs) if raw_pairs else 0.0
    return alpha, raw_rate


def _interval_alpha_diagnostic(units_ratings: Sequence[Sequence[Any]]) -> float | None:
    """Compute naive interval alpha on numeric ratings strictly to flag the M10 trap."""
    numeric_units: list[list[float]] = []
    for ratings in units_ratings:
        vals: list[float] = []
        for r in ratings:
            if isinstance(r, Decimal):
                vals.append(float(r))
            else:
                return None
        if len(vals) >= 2:
            numeric_units.append(vals)
    if not numeric_units:
        return None
    alpha_iv, _ = _krippendorff_alpha_generic(
        numeric_units,
        lambda a, b: (a - b) * (a - b),
    )
    return alpha_iv


def cluster_krippendorff_alpha_ci(
    units: Sequence[Mapping[str, Any]],
    *,
    level: str = "nominal",
    distance_fn: Callable[[Any, Any], float] | None = None,
    normalizer: Callable[[Any], Any] | None = None,
    n_boot: int = 2000,
    seed: int = 20261224,
    alpha_sig: float = 0.05,
    threshold: float = 0.800,
) -> dict[str, Any]:
    """Krippendorff alpha with whole-family_id cluster bootstrap 95% CI."""
    if not units:
        raise ValueError("units must not be empty")
    if n_boot <= 0:
        raise ValueError("n_boot must be positive")
    if not (0.0 < alpha_sig < 1.0):
        raise ValueError(f"invalid alpha_sig={alpha_sig}")

    if distance_fn is None:
        if level == "nominal":
            distance_fn = lambda a, b: 0.0 if a == b else 1.0  # noqa: E731
        elif level == "interval":
            distance_fn = lambda a, b: (float(a) - float(b)) ** 2  # noqa: E731
        else:
            raise ValueError(f"distance_fn required for level={level}")

    fam_groups: dict[str, list[list[Any]]] = defaultdict(list)
    all_norm_ratings: list[list[Any]] = []
    for u in units:
        fam = str(u["family_id"])
        raw_r = u["ratings"]
        norm_r = [normalizer(v) if (normalizer is not None and v is not None) else v for v in raw_r]
        fam_groups[fam].append(norm_r)
        all_norm_ratings.append(norm_r)

    point, raw_agreement = _krippendorff_alpha_generic(all_norm_ratings, distance_fn)
    clusters = list(fam_groups.values())
    n_fams = len(clusters)
    rng = random.Random(seed)
    samples: list[float] = []
    skipped = 0
    for _ in range(n_boot):
        drawn: list[list[Any]] = []
        for _ in range(n_fams):
            drawn.extend(clusters[rng.randrange(n_fams)])
        try:
            a_val, _ = _krippendorff_alpha_generic(drawn, distance_fn)
            samples.append(a_val)
        except ValueError:
            skipped += 1
    if not samples:
        raise ValueError("insufficient_pairable_units")
    samples.sort()
    eff = len(samples)
    lo_idx = max(0, int(math.floor((alpha_sig / 2.0) * eff)))
    hi_idx = min(eff - 1, int(math.ceil((1.0 - alpha_sig / 2.0) * eff)) - 1)
    ci_low = samples[lo_idx]
    ci_high = samples[hi_idx]
    return {
        "alpha": round(point, 6),
        "ci_low": round(ci_low, 6),
        "ci_high": round(ci_high, 6),
        "raw_agreement": round(raw_agreement, 6),
        "level": level,
        "n_units": len(units),
        "n_families": n_fams,
        "n_boot": n_boot,
        "n_boot_skipped": skipped,
        "gate_threshold": threshold,
        "passes_gate": ci_low >= threshold and skipped == 0,
    }


def eval_alpha_role(
    units: Sequence[Mapping[str, Any]],
    *,
    n_boot: int = 2000,
    seed: int = 20261224,
    threshold: float = DEFAULT_THRESHOLDS["alpha_role"],
) -> dict[str, Any]:
    res = cluster_krippendorff_alpha_ci(
        units,
        level="nominal",
        n_boot=n_boot,
        seed=seed,
        threshold=threshold,
    )
    return {"channel": "alpha_role", **res}


def eval_alpha_decimal(
    units: Sequence[Mapping[str, Any]],
    *,
    n_boot: int = 2000,
    seed: int = 20261224,
    threshold: float = DEFAULT_THRESHOLDS["alpha_decimal"],
    min_raw: float = DEFAULT_THRESHOLDS["alpha_decimal_raw"],
) -> dict[str, Any]:
    """Discrete exact Decimal equality + raw exact agreement (defeats M10 interval trap)."""
    res = cluster_krippendorff_alpha_ci(
        units,
        level="nominal_decimal_exact",
        normalizer=_normalize_decimal_token,
        distance_fn=lambda a, b: 0.0 if a == b else 1.0,
        n_boot=n_boot,
        seed=seed,
        threshold=threshold,
    )
    norm_rows = [[_normalize_decimal_token(v) for v in u["ratings"]] for u in units]
    iv_alpha = _interval_alpha_diagnostic(norm_rows)
    passes = bool(res["passes_gate"]) and res["raw_agreement"] >= min_raw
    trap_detected = (
        iv_alpha is not None
        and iv_alpha >= 0.900
        and not passes
    )
    return {
        "channel": "alpha_decimal",
        **res,
        "min_raw_agreement": min_raw,
        "passes_raw_gate": res["raw_agreement"] >= min_raw,
        "passes_gate": passes,
        "interval_alpha_diagnostic": round(iv_alpha, 6) if iv_alpha is not None else None,
        "interval_alpha_trap_detected": trap_detected,
    }


def eval_gamma_2d_iou(
    units: Sequence[Mapping[str, Any]],
    *,
    n_boot: int = 2000,
    seed: int = 20261224,
    threshold: float = DEFAULT_THRESHOLDS["gamma_2d_iou"],
) -> dict[str, Any]:
    def _geom_key(v: Any) -> Any:
        if isinstance(v, list):
            if v and isinstance(v[0], list):
                return tuple((float(p[0]), float(p[1])) for p in v)
            return tuple(float(x) for x in v)
        return v

    res = cluster_krippendorff_alpha_ci(
        units,
        level="spatial_iou",
        normalizer=_geom_key,
        distance_fn=lambda a, b: (1.0 - geom_iou(a, b)) ** 2,
        n_boot=n_boot,
        seed=seed,
        threshold=threshold,
    )
    return {"channel": "gamma_2d_iou", **res}


def eval_alpha_struct(
    units: Sequence[Mapping[str, Any]],
    *,
    n_boot: int = 2000,
    seed: int = 20261224,
    threshold: float = DEFAULT_THRESHOLDS["alpha_struct"],
) -> dict[str, Any]:
    def _struct_dist(a: Any, b: Any) -> float:
        sa, sb = _struct_signature(a), _struct_signature(b)
        if sa == sb:
            return 0.0
        set_a, set_b = set(sa[2]), set(sb[2])
        if not set_a and not set_b:
            return 1.0
        jaccard = len(set_a & set_b) / len(set_a | set_b)
        return 1.0 - jaccard

    res = cluster_krippendorff_alpha_ci(
        units,
        level="table_structure",
        normalizer=_struct_signature,
        distance_fn=_struct_dist,
        n_boot=n_boot,
        seed=seed,
        threshold=threshold,
    )
    return {"channel": "alpha_struct", **res}


def evaluate_four_channel_iaa(
    payload: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    n_boot: int = 2000,
    seed: int = 20261224,
    thresholds: Mapping[str, float] | None = None,
) -> dict[str, Any]:
    """Run all 4 IAA channels with family_id cluster bootstrap."""
    th = {**DEFAULT_THRESHOLDS, **(thresholds or {})}
    role_res = eval_alpha_role(payload["role"], n_boot=n_boot, seed=seed, threshold=th["alpha_role"])
    dec_res = eval_alpha_decimal(
        payload["decimal"],
        n_boot=n_boot,
        seed=seed + 1,
        threshold=th["alpha_decimal"],
        min_raw=th["alpha_decimal_raw"],
    )
    iou_res = eval_gamma_2d_iou(payload["iou"], n_boot=n_boot, seed=seed + 2, threshold=th["gamma_2d_iou"])
    struct_res = eval_alpha_struct(payload["struct"], n_boot=n_boot, seed=seed + 3, threshold=th["alpha_struct"])

    channels = {
        "alpha_role": role_res,
        "alpha_decimal": dec_res,
        "gamma_2d_iou": iou_res,
        "alpha_struct": struct_res,
    }
    failed = [name for name, res in channels.items() if not res["passes_gate"]]
    return {
        "schema": "iaa-four-channel/1",
        "passes_all": len(failed) == 0,
        "failed_channels": failed,
        "channels": channels,
    }
