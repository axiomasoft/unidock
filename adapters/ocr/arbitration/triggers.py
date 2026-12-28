"""Priority-sorted RetryTriggerRegistry fixing iter7 starvation of unknown-symbol triggers."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from PIL import Image

from adapters.ocr.arbitration.config import NumericColumnPolicy, RetryPolicy
from adapters.ocr.verification.cell_clean import clean_cell_once, has_edge_ink_bleed
from adapters.ocr.verification.symbol_probes.superscript import find_raised_superscript_comps

_NOISE_ADJ_RE = re.compile(r"[0-9][|\[\])(!/\\^]|[|\[\])(!/\\^][0-9]")
_EDGE_NOISE_CHARS = frozenset("|[]()!\\^")
_SUPERSCRIPT_SPLIT_RE = re.compile(r"^[23]\n[^\s]{1,3}$")
_LETTER_QMARK_RE = re.compile(r"[^\s0-9]\?(?:\s|$)")
_DIAM_CAND_RE = re.compile(r"[@#][0-9]")
_TRAILING_SEP_RE = re.compile(r"^[+−-]?[0-9][0-9 .,]*[.,]$")
_HAS_DIGIT_RE = re.compile(r"[0-9]")
_NARROW_INT_RE = re.compile(r"[+−-]?[0-9]{3,4}")
_DEFAULT_NUMERIC_COLUMN_POLICY = NumericColumnPolicy()
_DEFAULT_RETRY_POLICY = RetryPolicy()


def _line_has_edge_noise(text: str) -> bool:
    return any(
        (s := ln.strip()) and (s[0] in _EDGE_NOISE_CHARS or s[-1] in _EDGE_NOISE_CHARS) for ln in text.splitlines()
    )


@dataclass(frozen=True)
class TriggerContext:
    image: Image.Image
    cell: Mapping[str, Any]
    box: tuple[int, int, int, int]
    variants: tuple[str, ...]
    clean_cache: dict[tuple[int, tuple[int, int, int, int]], Any] | None = None
    is_numeric_col: bool = False


class RetryTrigger(Protocol):
    @property
    def name(self) -> str: ...

    def evaluate(self, ctx: TriggerContext, policy: RetryPolicy) -> int | None: ...


@dataclass(frozen=True)
class UnknownSymbolTrigger:
    """Highest priority (-1): never starved by edge-bleed or border-noise triggers."""

    name: str = "unknown_symbol"

    def evaluate(self, ctx: TriggerContext, policy: RetryPolicy) -> int | None:
        del policy
        if any(
            _SUPERSCRIPT_SPLIT_RE.fullmatch(v) or _LETTER_QMARK_RE.search(v) or _DIAM_CAND_RE.search(v)
            for v in ctx.variants
        ):
            return -1
        return None


@dataclass(frozen=True)
class EmptyInkTrigger:
    name: str = "empty_ink"

    def evaluate(self, ctx: TriggerContext, policy: RetryPolicy) -> int | None:
        if ctx.variants:
            return None
        left, top, right, bottom = ctx.box
        cw, ch = right - left, bottom - top
        ins = 2 if min(cw, ch) < 28 else 6
        if cw <= 2 * ins or ch <= 2 * ins:
            return None
        dark = sum(ctx.image.crop((left + ins, top + ins, right - ins, bottom - ins)).histogram()[:150])
        if dark < policy.empty_ink_min_sum:
            return None
        return 0 if (ctx.cell.get("columns") or (1,))[0] == 0 else 1


@dataclass(frozen=True)
class EdgeNoiseTrigger:
    name: str = "edge_noise"

    def evaluate(self, ctx: TriggerContext, policy: RetryPolicy) -> int | None:
        del policy
        return 0 if any(_NOISE_ADJ_RE.search(v) or _line_has_edge_noise(v) for v in ctx.variants) else None


@dataclass(frozen=True)
class EdgeBleedNumericTrigger:
    name: str = "edge_bleed_numeric"

    def evaluate(self, ctx: TriggerContext, policy: RetryPolicy) -> int | None:
        del policy
        if (
            ctx.variants
            and any(_HAS_DIGIT_RE.search(v) for v in ctx.variants)
            and has_edge_ink_bleed(ctx.image, ctx.box)
        ):
            return 0
        return None


@dataclass(frozen=True)
class RaisedSuperscriptUnitTrigger:
    name: str = "raised_superscript_unit"

    def evaluate(self, ctx: TriggerContext, policy: RetryPolicy) -> int | None:
        del policy
        if not any(len(v) <= 2 and v.isalpha() for v in ctx.variants):
            return None
        cleaned = clean_cell_once(ctx.image, ctx.box, cache=ctx.clean_cache)
        if cleaned.crop is not None and find_raised_superscript_comps(cleaned.crop) is not None:
            return 0
        return None


@dataclass(frozen=True)
class NarrowNumericTrigger:
    name: str = "narrow_numeric"

    def evaluate(self, ctx: TriggerContext, policy: RetryPolicy) -> int | None:
        cw = ctx.box[2] - ctx.box[0]
        if cw < policy.narrow_numeric_max_w_px and any(_NARROW_INT_RE.fullmatch(v) for v in ctx.variants):
            return 0
        return None


@dataclass(frozen=True)
class TrailingSeparatorTrigger:
    name: str = "trailing_separator"

    def evaluate(self, ctx: TriggerContext, policy: RetryPolicy) -> int | None:
        del policy
        return 0 if any(_TRAILING_SEP_RE.fullmatch(v) for v in ctx.variants) else None


@dataclass(frozen=True)
class FormulaCellTrigger:
    """Trigger bounded cell retry + dual-ONNX numeric consensus for arithmetic formula cells."""

    name: str = "formula_cell"

    def evaluate(self, ctx: TriggerContext, policy: RetryPolicy) -> int | None:
        del policy
        for v in ctx.variants:
            if any(ch.isascii() and ch.isdigit() for ch in v) and sum(1 for ch in v if ch in "+*/()") >= 2:
                return 0
        return None


@dataclass(frozen=True)
class NumericColumnSingleCharTrigger:
    """Trigger dual-ONNX digit consensus when a single alpha char appears inside a numeric column."""

    name: str = "numeric_col_single_char"

    def evaluate(self, ctx: TriggerContext, policy: RetryPolicy) -> int | None:
        del policy
        if not ctx.is_numeric_col:
            return None
        if any(len(v) == 1 and v.isalpha() for v in ctx.variants):
            return 0
        return None


def detect_numeric_columns(
    cells: list[Mapping[str, Any]] | tuple[Mapping[str, Any], ...],
    *,
    policy: NumericColumnPolicy = _DEFAULT_NUMERIC_COLUMN_POLICY,
) -> frozenset[int]:
    """Identify single-column indices dominated by pure ASCII integer cells."""
    total: dict[int, int] = {}
    ints: dict[int, int] = {}
    for cell in cells:
        cols = list(cell.get("columns") or ())
        if len(cols) != 2 or int(cols[1]) - int(cols[0]) != 1:
            continue
        texts = [
            str(v.get("text") or "").strip()
            for v in (cell.get("readings") or {}).values()
            if str(v.get("text") or "").strip()
        ]
        if not texts:
            continue
        c0 = int(cols[0])
        total[c0] = total.get(c0, 0) + 1
        if any(t.isascii() and t.isdigit() for t in texts):
            ints[c0] = ints.get(c0, 0) + 1
    return frozenset(
        c0
        for c0, cnt in total.items()
        if cnt >= policy.min_nonempty_cells and (ints.get(c0, 0) / cnt) >= policy.min_integer_ratio
    )


@dataclass(frozen=True)
class NumericDisagreementTrigger:
    name: str = "numeric_disagreement"

    def evaluate(self, ctx: TriggerContext, policy: RetryPolicy) -> int | None:
        del policy
        if len(set(ctx.variants)) > 1 and any(c.isdecimal() for text in ctx.variants for c in text):
            return 1
        return None


class RetryTriggerRegistry:
    """Evaluates ALL registered triggers and picks the minimum (highest-urgency) priority."""

    def __init__(
        self, triggers: list[RetryTrigger] | None = None, *, policy: RetryPolicy = _DEFAULT_RETRY_POLICY
    ) -> None:
        self.policy = policy
        self._triggers: list[RetryTrigger] = (
            list(triggers)
            if triggers is not None
            else [
                UnknownSymbolTrigger(),
                EmptyInkTrigger(),
                EdgeNoiseTrigger(),
                EdgeBleedNumericTrigger(),
                RaisedSuperscriptUnitTrigger(),
                NarrowNumericTrigger(),
                TrailingSeparatorTrigger(),
                FormulaCellTrigger(),
                NumericColumnSingleCharTrigger(),
                NumericDisagreementTrigger(),
            ]
        )

    def score(self, ctx: TriggerContext) -> int | None:
        """Return lowest (most urgent) priority across ALL matching triggers, or None."""
        best: int | None = None
        for trig in self._triggers:
            prio = trig.evaluate(ctx, self.policy)
            if prio is not None and (best is None or prio < best):
                best = prio
        return best


def default_retry_trigger_registry(policy: RetryPolicy = _DEFAULT_RETRY_POLICY) -> RetryTriggerRegistry:
    return RetryTriggerRegistry(policy=policy)


__all__ = [
    "EdgeBleedNumericTrigger",
    "EdgeNoiseTrigger",
    "EmptyInkTrigger",
    "FormulaCellTrigger",
    "NarrowNumericTrigger",
    "NumericColumnSingleCharTrigger",
    "NumericDisagreementTrigger",
    "RaisedSuperscriptUnitTrigger",
    "RetryTrigger",
    "RetryTriggerRegistry",
    "TrailingSeparatorTrigger",
    "TriggerContext",
    "UnknownSymbolTrigger",
    "default_retry_trigger_registry",
    "detect_numeric_columns",
]
