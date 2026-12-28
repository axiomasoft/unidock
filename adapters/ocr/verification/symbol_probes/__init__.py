"""Typed SymbolProbeRegistry returning explicit VerificationReceipt records."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Protocol

from PIL import Image

from adapters.ocr.contracts.readings import VerificationReceipt
from adapters.ocr.verification.symbol_probes.config import SymbolProbePolicy
from adapters.ocr.verification.symbol_probes.second_voice import (
    prefer_eslav_second_voice,
    prefer_numeric_consensus,
    recognize_eslav_lines,
    recognize_numeric_voice,
    tight_ink_line_crops,
)
from adapters.ocr.verification.symbol_probes.slashed_ring import (
    has_slashed_diameter_cc,
    restore_slashed_diameter,
)
from adapters.ocr.verification.symbol_probes.superscript import (
    find_raised_superscript_comps,
    probe_superscript_cc,
)

_LETTER_QMARK_RE = re.compile(r"([^\s0-9])\?(?=\s|$)")
_SUPERSCRIPT_SPLIT_RE = re.compile(r"^[23]\n[^\s]{1,3}$")


@dataclass(frozen=True)
class ProbeContext:
    clean_crop: Image.Image
    base_text: str
    prep_text: str
    eslav_text: str | None
    ctc_stats: dict[str, Any] | None
    dpi: int = 300
    eslav_engine: Any = None
    tess_fn: Any = None
    upscale_fn: Any = None
    v6_text: str | None = None
    v6_stats: dict[str, Any] | None = None


class SymbolProbe(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def priority(self) -> int: ...

    def probe(self, ctx: ProbeContext, policy: SymbolProbePolicy) -> VerificationReceipt | None: ...


@dataclass(frozen=True)
class SuperscriptProbe:
    name: str = "superscript_cc"
    priority: int = 0

    def probe(self, ctx: ProbeContext, policy: SymbolProbePolicy) -> VerificationReceipt | None:
        sup_char, base_crop, sup_conf = probe_superscript_cc(
            ctx.clean_crop, dpi=ctx.dpi, eslav_engine=ctx.eslav_engine, tess_fn=ctx.tess_fn, policy=policy
        )
        if sup_char is None:
            return None
        q_base = (
            ctx.prep_text
            if (ctx.prep_text and _LETTER_QMARK_RE.search(ctx.prep_text) and len(ctx.prep_text) < len(ctx.base_text))
            else ctx.base_text
        )
        if q_base and _LETTER_QMARK_RE.search(q_base):
            resolved = _LETTER_QMARK_RE.sub(rf"\1{sup_char}", q_base, count=1)
            return VerificationReceipt(
                "superscript_qmark", True, "superscript_qmark", q_base, resolved, sup_conf, {"sup": sup_char}
            )
        if (len(ctx.base_text) <= 4 or _SUPERSCRIPT_SPLIT_RE.fullmatch(ctx.base_text)) and base_crop is not None:
            b_txt = self._read_base_char(base_crop, ctx)
            if len(b_txt) == 1 and b_txt.isalpha():
                return VerificationReceipt(
                    "superscript_cc",
                    True,
                    "superscript_cc",
                    ctx.base_text,
                    f"{b_txt}{sup_char}",
                    sup_conf,
                    {"sup": sup_char},
                )
        return None

    @staticmethod
    def _read_base_char(base_crop: Image.Image, ctx: ProbeContext) -> str:
        b_txt = ""
        if ctx.tess_fn is not None and ctx.upscale_fn is not None:
            try:
                view = ctx.upscale_fn(base_crop, median_cap_px=20.0, min_ratio=2.5, pad=16)[0]
                b_txt = "".join(str(w.get("text") or "").strip() for w in ctx.tess_fn(view, ctx.dpi, psm=10)).strip()
            except Exception:
                b_txt = ""
        if not b_txt and ctx.eslav_text:
            b_txt = ctx.eslav_text.splitlines()[0].strip()
        if len(b_txt) == 1 and b_txt.isalpha():
            return b_txt.lower()
        return ctx.base_text.lower() if (len(ctx.base_text) == 1 and ctx.base_text.isalpha()) else ""


@dataclass(frozen=True)
class SlashedDiameterProbe:
    name: str = "slashed_diameter"
    priority: int = 1

    def probe(self, ctx: ProbeContext, policy: SymbolProbePolicy) -> VerificationReceipt | None:
        diam = restore_slashed_diameter(ctx.clean_crop, ctx.base_text, ctx.eslav_text, policy=policy)
        if diam is None:
            return None
        conf = float((ctx.ctc_stats or {}).get("mean_confidence", 0.9))
        return VerificationReceipt(
            "slashed_diameter", True, "slashed_ring_verified", ctx.base_text, diam, conf, {"eslav_used": True}
        )


@dataclass(frozen=True)
class NumericConsensusProbe:
    """Dual-ONNX (eslav + pp_ocrv6) ASCII numeric/formula consensus with explicit receipt."""

    name: str = "pp_ocrv6_num_consensus"
    priority: int = 1

    def probe(self, ctx: ProbeContext, policy: SymbolProbePolicy) -> VerificationReceipt | None:
        cand, meta = prefer_numeric_consensus(
            ctx.base_text, ctx.eslav_text, ctx.ctc_stats, ctx.v6_text, ctx.v6_stats, policy=policy
        )
        if cand is None or meta is None:
            return None
        return VerificationReceipt(
            "pp_ocrv6_num_consensus",
            True,
            str((meta.get("receipt") or {}).get("reason") or "dual_onnx_consensus"),
            ctx.base_text,
            cand,
            float(meta["conf"]),
            dict((meta.get("receipt") or {}).get("evidence") or {}),
        )


@dataclass(frozen=True)
class SecondVoiceProbe:
    name: str = "eslav_high_conf"
    priority: int = 2

    def probe(self, ctx: ProbeContext, policy: SymbolProbePolicy) -> VerificationReceipt | None:
        cand, meta = prefer_eslav_second_voice(ctx.base_text, ctx.eslav_text, ctx.ctc_stats, policy=policy)
        if cand is None or meta is None:
            return None
        return VerificationReceipt("eslav_high_conf", True, "ctc_margin_ok", ctx.base_text, cand, float(meta["conf"]))


_DEFAULT_SYMBOL_PROBE_POLICY = SymbolProbePolicy()


class SymbolProbeRegistry:
    """Ordered plugin registry running symbol verification probes with zero global caches."""

    def __init__(
        self, probes: list[SymbolProbe] | None = None, *, policy: SymbolProbePolicy = _DEFAULT_SYMBOL_PROBE_POLICY
    ) -> None:
        self.policy = policy
        items: list[SymbolProbe] = (
            list(probes)
            if probes is not None
            else [
                SuperscriptProbe(),
                SlashedDiameterProbe(),
                NumericConsensusProbe(),
                SecondVoiceProbe(),
            ]
        )
        self._probes: list[SymbolProbe] = sorted(items, key=lambda p: (p.priority, p.name))

    def run(self, ctx: ProbeContext) -> VerificationReceipt | None:
        for probe in self._probes:
            receipt = probe.probe(ctx, self.policy)
            if receipt is not None and receipt.verified:
                return receipt
        return None


def default_symbol_probe_registry(policy: SymbolProbePolicy = _DEFAULT_SYMBOL_PROBE_POLICY) -> SymbolProbeRegistry:
    return SymbolProbeRegistry(policy=policy)


__all__ = [
    "NumericConsensusProbe",
    "ProbeContext",
    "SecondVoiceProbe",
    "SlashedDiameterProbe",
    "SuperscriptProbe",
    "SymbolProbe",
    "SymbolProbePolicy",
    "SymbolProbeRegistry",
    "default_symbol_probe_registry",
    "find_raised_superscript_comps",
    "has_slashed_diameter_cc",
    "prefer_eslav_second_voice",
    "prefer_numeric_consensus",
    "probe_superscript_cc",
    "recognize_eslav_lines",
    "recognize_numeric_voice",
    "restore_slashed_diameter",
    "tight_ink_line_crops",
]
