"""Normalized parameter and token-attribute extraction helpers for TZ (zero regex imports)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from adapters.extensions.base import NumericObservation


def norm_text(text: str) -> str:
    return " ".join((text or "").split()).casefold().replace("ё", "е")


def norm_unit(unit: str | None) -> str:
    return (unit or "").strip().casefold().rstrip(".,;")


def extract_from_numbers(
    unit_map: Mapping[str, str],
    numbers: Sequence[NumericObservation],
) -> dict[str, list[str]]:
    extracted: dict[str, list[str]] = {}
    grouped: dict[int, tuple[str, list[str]]] = {}

    for obs in numbers:
        unit_key = norm_unit(obs.unit)
        unit_key_dot = (obs.unit or "").strip().casefold()
        param = unit_map.get(unit_key) or unit_map.get(unit_key_dot)
        if not param:
            continue
        if obs.dimension_group is not None:
            entry = grouped.setdefault(obs.dimension_group, (param, []))
            entry[1].append(obs.raw_lexeme)
        else:
            extracted.setdefault(param, [])
            if obs.raw_lexeme not in extracted[param]:
                extracted[param].append(obs.raw_lexeme)

    for param, vals in grouped.values():
        joined = "×".join(vals)
        extracted.setdefault(param, [])
        if joined not in extracted[param]:
            extracted[param].append(joined)
    return extracted


def extract_token_attributes(
    weights: Mapping[str, Any],
    text: str,
) -> dict[str, list[str]]:
    rating_prefixes = tuple(norm_text(p) for p in weights.get("rating_prefixes", ()))
    std_tokens = tuple(norm_text(t) for t in weights.get("standard_tokens", ()))
    tokens = [tok.strip(",.;:()") for tok in text.split()]
    out: dict[str, list[str]] = {}

    for i, tok in enumerate(tokens):
        low = norm_text(tok)
        if not low:
            continue
        for pref in rating_prefixes:
            if low.startswith(pref) and len(low) > len(pref) and low[len(pref) :].isdigit():
                val = tok.upper()
                out.setdefault("rating", [])
                if val not in out["rating"]:
                    out["rating"].append(val)
        if low in std_tokens and i + 1 < len(tokens):
            # Capture short standard identifier token sequence without regex.
            parts = [tok]
            j = i + 1
            while j < len(tokens) and j <= i + 2:
                nxt = tokens[j]
                if any(ch.isdigit() for ch in nxt) or len(nxt) == 1:
                    parts.append(nxt)
                    j += 1
                else:
                    break
            if len(parts) >= 2:
                val = " ".join(parts)
                out.setdefault("standard", [])
                if val not in out["standard"]:
                    out["standard"].append(val)
    return out


def merge_params(
    weights: Mapping[str, Any],
    numbers: Sequence[NumericObservation],
    text: str,
) -> dict[str, list[str]]:
    merged = extract_from_numbers(weights["unit_to_parameter"], numbers)
    for key, vals in extract_token_attributes(weights, text).items():
        target = merged.setdefault(key, [])
        for v in vals:
            if v not in target:
                target.append(v)
    return merged
