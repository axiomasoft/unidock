"""Shared text script detection, whitespace normalization, and CTC proxy helpers."""

from __future__ import annotations

from collections.abc import Sequence
import math


def detect_mixed_script(text: str) -> bool:
    """Return True when Cyrillic and ASCII Latin letters coexist in a string."""
    if not text:
        return False
    has_cyr = has_lat = False
    for ch in text:
        low = ch.lower()
        if ("а" <= low <= "я") or low == "ё":
            has_cyr = True
        elif "a" <= low <= "z":
            has_lat = True
        if has_cyr and has_lat:
            return True
    return False


def normalize_whitespace(text: str | None) -> str:
    """Collapse internal runs of whitespace into single ASCII spaces."""
    return " ".join((text or "").split())


def baseline_line_order(boxes: Sequence[Sequence[float]], *, y_tol: float = 8.0) -> list[int]:
    """Return indices ordered top-to-bottom by baseline bands, then left-to-right."""
    if not boxes:
        return []
    tol = max(1.0, float(y_tol))
    indexed = [(idx, 0.5 * (float(b[1]) + float(b[3])), float(b[0])) for idx, b in enumerate(boxes)]
    indexed.sort(key=lambda item: (item[1], item[2]))
    bands: list[list[tuple[int, float, float]]] = [[indexed[0]]]
    for item in indexed[1:]:
        anchor_y = bands[-1][0][1]
        if abs(item[1] - anchor_y) <= tol:
            bands[-1].append(item)
        else:
            bands.append([item])
    order: list[int] = []
    for band in bands:
        band.sort(key=lambda item: item[2])
        order.extend(item[0] for item in band)
    return order


def synthesize_ctc_stats_from_summary(w_min: float, w_mean: float) -> dict[str, float]:
    """Synthesize conservative CTC-like stats from min/mean confidences in [0, 1]."""
    lo = max(0.0, min(1.0, float(w_min)))
    mu = max(0.0, min(1.0, float(w_mean)))
    p = max(1e-4, min(1.0 - 1e-4, mu))
    ent = -(p * math.log(p) + (1.0 - p) * math.log(1.0 - p)) * 2.0
    return {
        "min_margin": round(max(0.0, min(1.0, 2.0 * lo - 1.0)), 4),
        "mean_margin": round(max(0.0, min(1.0, 2.0 * mu - 1.0)), 4),
        "mean_entropy": round(ent, 4),
        "mean_confidence": round(mu, 4),
    }


def synthesize_ctc_stats_from_word_confs(word_confs: Sequence[float]) -> dict[str, float] | None:
    """Synthesize conservative CTC-like margin/entropy statistics from word confidences."""
    if not word_confs:
        return None
    norm = [max(0.0, min(1.0, float(c) / 100.0 if float(c) > 1.0 else float(c))) for c in word_confs]
    return synthesize_ctc_stats_from_summary(min(norm), sum(norm) / len(norm))


__all__ = [
    "baseline_line_order",
    "detect_mixed_script",
    "normalize_whitespace",
    "synthesize_ctc_stats_from_summary",
    "synthesize_ctc_stats_from_word_confs",
]
