"""Data types and cell/bundle helpers for the 5-level hybrid verification cascade."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from adapters.ocr.contracts.cascade import CascadePolicy
from adapters.ocr.contracts.evidence import EvidenceBundle, crop_evidence_with_border_check


@dataclass(frozen=True)
class CascadeDecision:
    target_id: str
    action: str  # "accept_local" | "review_local" | "escalate_gpu" | "escalate_agent" | "gap"
    reason: str
    confidence: float
    engine_used: str | None = None
    bundle: EvidenceBundle | None = None
    gaps: tuple[str, ...] = ()
    stratum: tuple[str, str] | None = None
    zone: str | None = None
    grc_k: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_id": self.target_id,
            "action": self.action,
            "reason": self.reason,
            "confidence": round(self.confidence, 4),
            "engine_used": self.engine_used,
            "bundle": self.bundle.to_metadata_dict() if self.bundle is not None else None,
            "gaps": list(self.gaps),
            "stratum": list(self.stratum) if self.stratum else None,
            "zone": self.zone,
            "grc_k": self.grc_k,
        }


@dataclass(frozen=True)
class CascadeReport:
    scheme: str
    page_status: str
    threshold: float
    summary: dict[str, Any]
    decisions: tuple[CascadeDecision, ...]
    gaps: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return dict(
            scheme=self.scheme,
            page_status=self.page_status,
            threshold=round(self.threshold, 4),
            summary=self.summary,
            decisions=[d.to_dict() for d in self.decisions],
            gaps=list(self.gaps),
        )


@dataclass(frozen=True)
class DocumentCascadeReport:
    scheme: str
    algorithm: str
    decisions: dict[str, str]
    bundles: tuple[dict[str, Any], ...]
    wallet_summary: dict[str, Any]
    total_expected_loss: Decimal | None = None
    gaps: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "scheme": self.scheme,
            "algorithm": self.algorithm,
            "decisions": dict(self.decisions),
            "bundles": list(self.bundles),
            "wallet_summary": self.wallet_summary,
            "total_expected_loss": str(self.total_expected_loss) if self.total_expected_loss is not None else None,
            "gaps": list(self.gaps),
        }


def _cell_records(records):
    idx = 0
    for row_no, rec in enumerate(records, 1):
        if rec.get("kind") == "cell":
            yield idx, row_no, rec
            idx += 1


def _mixed_script(text: str) -> bool:
    from adapters.common.text import detect_mixed_script

    return detect_mixed_script(text)


def _synthesize_ctc_stats(word_confs: list[float]) -> dict[str, float] | None:
    from adapters.common.text import synthesize_ctc_stats_from_word_confs

    return synthesize_ctc_stats_from_word_confs(word_confs)


def _cell_critic_metadata(cell: dict, word_confs: dict[int, float]) -> dict[str, Any]:
    from adapters.ocr.arbitration.reading_arbiter import ReadingArbiter, winning_word_confs
    from adapters.ocr.contracts import ObservationWireCodec

    merged = ObservationWireCodec.merged_cell_readings(cell)
    arb = ReadingArbiter().arbitrate(cell)
    raw_confs = winning_word_confs(cell, word_confs)
    confs = [max(0.0, min(1.0, c / 100.0 if c > 1.0 else c)) for c in raw_confs]
    explicit_ctc: dict[str, Any] | None = None
    mixed = False
    for rk in [k for k in merged if k != "ocr"] or list(merged):
        rd = merged.get(rk)
        if not isinstance(rd, dict):
            continue
        if explicit_ctc is None and isinstance(rd.get("ctc_stats"), dict):
            explicit_ctc = dict(rd["ctc_stats"])
        mixed = mixed or _mixed_script(str(rd.get("text") or ""))
    y1 = arb.text
    y2 = "" if arb.resolved_conflict else next((t for t in arb.alternatives if t != y1), "")
    return {
        "readings": merged,
        "word_confidences": confs,
        "ctc_stats": explicit_ctc if explicit_ctc is not None else _synthesize_ctc_stats(confs),
        "mixed_script": mixed,
        "y1": y1,
        "y2": y2,
        "resolution": arb.to_resolution_dict(),
    }


def _build_bundle(
    *,
    cell: dict,
    card: dict,
    page_image,
    policy: CascadePolicy,
    header: str,
    footnotes: tuple[str, ...],
    address_base: dict | None,
) -> EvidenceBundle | None:
    if page_image is None or not cell.get("box"):
        return None
    try:
        png, size, _, border_contact = crop_evidence_with_border_check(
            page_image, tuple(cell["box"]), dpi=policy.evidence_dpi
        )
    except Exception:
        return None
    addr = dict(address_base or {})
    addr.update(rows=cell.get("rows"), columns=cell.get("columns"))
    return EvidenceBundle.create(
        address=addr,
        png_bytes=png,
        image_size=size,
        dpi=policy.evidence_dpi,
        pdf_mpt=cell.get("pdf_mpt"),
        header=header,
        footnotes=footnotes,
        candidates=tuple(card.get("candidates") or ()),
        conflict_card=card,
        packing_mode="two_scale_same_turn_cpi" if border_contact else "cell",
        border_ink_contact=border_contact,
    )
