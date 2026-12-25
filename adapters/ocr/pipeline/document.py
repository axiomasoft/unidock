"""Large-document primitives: Hamming table-schema drift and 2-pass footnote/modifier collection."""
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
import re
from typing import Any

_DEFAULT_UNIT_RE = re.compile(r"(?:%|шт\.?|кг|г|т|м[²³23]?|км|л|ч)", re.I)
_INT_RE = re.compile(r"[+−-]?[0-9]{1,3}(?:[\s\u00a0][0-9]{3})*|[+−-]?[0-9]+")
_DEC_RE = re.compile(r"[+−-]?[0-9]+(?:[\s\u00a0][0-9]{3})*[.,][0-9]+")
_INDEX_RE = re.compile(r"[1-9][0-9]*\.?")
_GENERIC_FOOTNOTE_RE = re.compile(r"^\s*(?:[*†‡]+|\(\d+\))\s*.+")


@dataclass(frozen=True)
class ModifierRules:
    """Optional external modifier rules supplied by a domain extension or caller."""

    scale: tuple[tuple[re.Pattern[str], int, str], ...] = ()
    vat: tuple[tuple[re.Pattern[str], str], ...] = ()
    currency: tuple[tuple[re.Pattern[str], str], ...] = ()
    footnote: re.Pattern[str] = _GENERIC_FOOTNOTE_RE
    unit: re.Pattern[str] = _DEFAULT_UNIT_RE


def classify_cell_type(text: str | None, *, unit: re.Pattern[str] | None = None) -> str:
    """Map a raw cell string to a coarse structural type for drift detection."""
    s = (text or "").strip().replace("\u00a0", " ")
    if not s:
        return "empty"
    if s.startswith("="):
        return "formula"
    if _DEC_RE.fullmatch(s):
        return "decimal"
    if _INT_RE.fullmatch(s):
        if _INDEX_RE.fullmatch(s) and len(s.rstrip(".")) <= 4:
            return "index"
        return "integer"
    unit_re = unit if unit is not None else _DEFAULT_UNIT_RE
    if unit_re.fullmatch(s):
        return "unit"
    return "text"


def row_signature(row_cells: Sequence[str | None], *, unit: re.Pattern[str] | None = None) -> tuple[str, ...]:
    return tuple(classify_cell_type(c, unit=unit) for c in row_cells)


def hamming_distance(sig_a: Sequence[str], sig_b: Sequence[str]) -> float:
    """Normalized Hamming distance in [0, 1], counting column-count mismatches as diffs."""
    max_len = max(len(sig_a), len(sig_b))
    if max_len == 0:
        return 0.0
    diffs = 0
    for i in range(max_len):
        a = sig_a[i] if i < len(sig_a) else "<missing>"
        b = sig_b[i] if i < len(sig_b) else "<missing>"
        if a != b:
            diffs += 1
    return diffs / max_len


@dataclass(frozen=True)
class DriftAlert:
    row_index: int
    distance: float
    baseline: tuple[str, ...]
    observed: tuple[str, ...]
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return dict(
            row_index=self.row_index,
            distance=round(self.distance, 4),
            baseline=list(self.baseline),
            observed=list(self.observed),
            reason=self.reason,
        )


def detect_table_drift(
    rows: Sequence[Sequence[str | None]],
    *,
    baseline_rows: int = 3,
    threshold: float = 0.45,
    unit: re.Pattern[str] | None = None,
) -> tuple[DriftAlert, ...]:
    """Detect column-schema shifts across a large table using Hamming drift."""
    if len(rows) <= baseline_rows or baseline_rows <= 0:
        return ()
    sigs = [row_signature(r, unit=unit) for r in rows]
    width = max(len(s) for s in sigs[:baseline_rows])
    baseline = tuple(
        Counter(s[col] if col < len(s) else "<missing>" for s in sigs[:baseline_rows]).most_common(1)[0][0]
        for col in range(width)
    )
    alerts: list[DriftAlert] = []
    for idx in range(baseline_rows, len(sigs)):
        sig = sigs[idx]
        if all(t == "empty" for t in sig):
            continue
        dist = hamming_distance(baseline, sig)
        if dist >= threshold:
            reason = "column_count_shift" if len(sig) != len(baseline) else "column_type_drift"
            alerts.append(DriftAlert(idx, dist, baseline, sig, reason))
    return tuple(alerts)


@dataclass(frozen=True)
class GlobalModifiers:
    scale_multiplier: int
    scale_label: str | None
    vat_mode: str | None
    vat_rate_pct: str | None
    currency: str | None
    footnotes: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return dict(
            scale_multiplier=self.scale_multiplier,
            scale_label=self.scale_label,
            vat_mode=self.vat_mode,
            vat_rate_pct=self.vat_rate_pct,
            currency=self.currency,
            footnotes=list(self.footnotes),
        )


def collect_global_modifiers(
    pages: Sequence[dict[str, Any]],
    rules: ModifierRules = ModifierRules(),
) -> GlobalModifiers:
    """Pass 1 (tail-to-head): collect global modifiers and footnotes using caller-supplied rules."""
    scale_multiplier = 1
    scale_label: str | None = None
    vat_mode: str | None = None
    vat_rate_pct: str | None = None
    currency: str | None = None
    footnotes: list[str] = []
    seen_notes: set[str] = set()

    for page in reversed(pages):
        text = str(page.get("text") or "")
        for line in reversed(text.splitlines()):
            stripped = line.strip()
            if not stripped:
                continue
            if rules.footnote.match(stripped) and stripped not in seen_notes:
                seen_notes.add(stripped)
                footnotes.append(stripped)
            if scale_label is None:
                for pat, mult, label in rules.scale:
                    if pat.search(stripped):
                        scale_multiplier = mult
                        scale_label = label
                        break
            if vat_mode is None:
                for pat, mode in rules.vat:
                    m = pat.search(stripped)
                    if m:
                        vat_mode = mode
                        vat_rate_pct = m.group(1).replace(",", ".") if m.lastindex else None
                        break
            if currency is None:
                for pat, code in rules.currency:
                    if pat.search(stripped):
                        currency = code
                        break

    footnotes.reverse()
    return GlobalModifiers(
        scale_multiplier=scale_multiplier,
        scale_label=scale_label,
        vat_mode=vat_mode,
        vat_rate_pct=vat_rate_pct,
        currency=currency,
        footnotes=tuple(footnotes),
    )


def attach_modifiers_to_pages(
    pages: Sequence[dict[str, Any]],
    modifiers: GlobalModifiers,
) -> list[dict[str, Any]]:
    """Pass 2: attach collected global modifiers/footnotes to each page copy without mutating inputs."""
    payload = modifiers.to_dict()
    return [{**page, "global_modifiers": payload} for page in pages]
