"""Large-document primitives: Hamming table-schema drift and 2-pass footnote/modifier collection."""

import math
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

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
    unit: re.Pattern[str] | None = None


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
    if unit is not None and unit.fullmatch(s):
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


_DEFAULT_MODIFIER_RULES = ModifierRules()


def collect_global_modifiers(
    pages: Sequence[dict[str, Any]],
    rules: ModifierRules = _DEFAULT_MODIFIER_RULES,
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


@dataclass(frozen=True)
class DriftFeatures:
    """Continuous schema-drift features exported for calibrated uncertainty / LTT monitoring."""

    hamming_mean: float
    hamming_max: float
    col_count_delta_ratio: float
    type_entropy_delta: float
    drift_rate: float
    table_schema_hamming_dist: float = 0.0
    col_width_drift_pct: float = 0.0
    page_boundary_row_flag: float = 0.0

    def to_dict(self) -> dict[str, float]:
        return {
            "hamming_mean": round(self.hamming_mean, 6),
            "hamming_max": round(self.hamming_max, 6),
            "col_count_delta_ratio": round(self.col_count_delta_ratio, 6),
            "type_entropy_delta": round(self.type_entropy_delta, 6),
            "drift_rate": round(self.drift_rate, 6),
            "table_schema_hamming_dist": round(self.table_schema_hamming_dist, 6),
            "col_width_drift_pct": round(self.col_width_drift_pct, 6),
            "page_boundary_row_flag": round(self.page_boundary_row_flag, 6),
        }


def _col_width_drift_ratio(
    obs_widths: Sequence[float] | None,
    base_widths: Sequence[float] | None,
) -> float:
    if not obs_widths or not base_widths:
        return 0.0
    n = min(len(obs_widths), len(base_widths))
    if n == 0:
        return 0.0
    deltas: list[float] = []
    for i in range(n):
        bw = float(base_widths[i])
        ow = float(obs_widths[i])
        if bw > 0.0 and math.isfinite(bw) and math.isfinite(ow):
            deltas.append(abs(ow - bw) / bw)
    if len(obs_widths) != len(base_widths):
        deltas.append(abs(len(obs_widths) - len(base_widths)) / max(1, len(base_widths)))
    return sum(deltas) / len(deltas) if deltas else 0.0


def extract_row_drift_features(
    rows: Sequence[Sequence[str | None]],
    *,
    col_widths: Sequence[Sequence[float]] | None = None,
    baseline_col_widths: Sequence[float] | None = None,
    page_breaks: Sequence[int] = (),
    baseline_rows: int = 3,
    unit: re.Pattern[str] | None = None,
) -> tuple[dict[str, float], ...]:
    """Export per-row continuous drift features for calibrated uncertainty scoring."""
    if not rows:
        return ()
    sigs = [row_signature(r, unit=unit) for r in rows]
    b_n = max(1, min(len(sigs), baseline_rows))
    width = max(len(s) for s in sigs[:b_n])
    baseline = tuple(
        Counter(s[col] if col < len(s) else "<missing>" for s in sigs[:b_n]).most_common(1)[0][0]
        for col in range(width)
    )
    base_w = list(baseline_col_widths) if baseline_col_widths is not None else None
    if base_w is None and col_widths:
        first_w = [w for w in col_widths[:b_n] if w]
        if first_w:
            max_c = max(len(w) for w in first_w)
            base_w = [
                sum(float(w[c]) for w in first_w if c < len(w)) / max(1, sum(1 for w in first_w if c < len(w)))
                for c in range(max_c)
            ]
    break_set = {int(b) for b in page_breaks}
    out: list[dict[str, float]] = []
    for idx, sig in enumerate(sigs):
        h_dist = hamming_distance(baseline, sig) if idx >= b_n else 0.0
        obs_w = col_widths[idx] if (col_widths is not None and idx < len(col_widths)) else None
        w_drift = _col_width_drift_ratio(obs_w, base_w) if idx >= b_n else 0.0
        boundary = 1.0 if (idx in break_set or (idx - 1) in break_set) else 0.0
        out.append(
            {
                "table_schema_hamming_dist": round(h_dist, 6),
                "col_width_drift_pct": round(w_drift, 6),
                "page_boundary_row_flag": boundary,
            }
        )
    return tuple(out)


@dataclass(frozen=True)
class SchemaEpochReport:
    schema_epoch: int
    mutation_rows: tuple[int, ...]
    alerts: tuple[DriftAlert, ...]
    features: DriftFeatures

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_epoch": self.schema_epoch,
            "mutation_rows": list(self.mutation_rows),
            "alerts": [a.to_dict() for a in self.alerts],
            "features": self.features.to_dict(),
        }


def _type_entropy(sigs: Sequence[Sequence[str]]) -> float:
    counts: Counter[str] = Counter(tok for s in sigs for tok in s if tok != "empty")
    total = sum(counts.values())
    if total == 0:
        return 0.0
    ent = 0.0
    for c in counts.values():
        p = c / total
        ent -= p * math.log2(p)
    return ent


def track_schema_epoch_drift(
    rows: Sequence[Sequence[str | None]],
    *,
    header_rows: Sequence[Sequence[str]] = (),
    baseline_rows: int = 3,
    threshold: float = 0.45,
    unit: re.Pattern[str] | None = None,
    col_widths: Sequence[Sequence[float]] | None = None,
    page_breaks: Sequence[int] = (),
) -> SchemaEpochReport:
    """Track `schema_epoch` mutations and export continuous drift features across rows."""
    if len(rows) <= baseline_rows or baseline_rows <= 0:
        return SchemaEpochReport(
            schema_epoch=0,
            mutation_rows=(),
            alerts=(),
            features=DriftFeatures(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
        )
    sigs = [row_signature(r, unit=unit) for r in rows]
    width = max(len(s) for s in sigs[:baseline_rows])
    baseline = tuple(
        Counter(s[col] if col < len(s) else "<missing>" for s in sigs[:baseline_rows]).most_common(1)[0][0]
        for col in range(width)
    )
    base_entropy = _type_entropy(sigs[:baseline_rows])
    header_set = {tuple(str(c).strip().casefold() for c in hr) for hr in header_rows if hr}
    base_widths: list[float] | None = None
    if col_widths:
        first_w = [w for w in col_widths[:baseline_rows] if w]
        if first_w:
            max_c = max(len(w) for w in first_w)
            base_widths = [
                sum(float(w[c]) for w in first_w if c < len(w)) / max(1, sum(1 for w in first_w if c < len(w)))
                for c in range(max_c)
            ]
    break_set = {int(b) for b in page_breaks}

    epoch = 0
    mutation_rows: list[int] = []
    alerts: list[DriftAlert] = []
    distances: list[float] = []
    col_deltas: list[float] = []
    width_drifts: list[float] = []
    boundary_hits = 0
    active_baseline = baseline
    active_width = max(1, len(baseline))

    for idx in range(baseline_rows, len(sigs)):
        sig = sigs[idx]
        if all(t == "empty" for t in sig):
            continue
        dist = hamming_distance(active_baseline, sig)
        distances.append(dist)
        col_deltas.append(abs(len(sig) - active_width) / active_width)
        obs_w = col_widths[idx] if (col_widths is not None and idx < len(col_widths)) else None
        width_drifts.append(_col_width_drift_ratio(obs_w, base_widths))
        if idx in break_set or (idx - 1) in break_set:
            boundary_hits += 1
        is_header_change = False
        if header_set:
            norm_row = tuple(str(c or "").strip().casefold() for c in rows[idx])
            if norm_row in header_set:
                is_header_change = True
        if dist >= threshold:
            reason = "column_count_shift" if len(sig) != len(active_baseline) else "column_type_drift"
            alerts.append(DriftAlert(idx, dist, active_baseline, sig, reason))
            if len(sig) != len(active_baseline) or is_header_change or dist >= min(0.85, threshold + 0.25):
                epoch += 1
                mutation_rows.append(idx)
                active_baseline = sig
                active_width = max(1, len(sig))

    obs_entropy = _type_entropy(sigs[baseline_rows:])
    h_mean = sum(distances) / len(distances) if distances else 0.0
    h_max = max(distances) if distances else 0.0
    c_ratio = sum(col_deltas) / len(col_deltas) if col_deltas else 0.0
    d_rate = len(alerts) / len(distances) if distances else 0.0
    w_mean = sum(width_drifts) / len(width_drifts) if width_drifts else 0.0
    b_flag = 1.0 if boundary_hits > 0 else 0.0
    features = DriftFeatures(
        hamming_mean=h_mean,
        hamming_max=h_max,
        col_count_delta_ratio=c_ratio,
        type_entropy_delta=obs_entropy - base_entropy,
        drift_rate=d_rate,
        table_schema_hamming_dist=h_mean,
        col_width_drift_pct=w_mean,
        page_boundary_row_flag=b_flag,
    )
    return SchemaEpochReport(
        schema_epoch=epoch,
        mutation_rows=tuple(mutation_rows),
        alerts=tuple(alerts),
        features=features,
    )
