"""5-level hybrid verification cascade router (cpu-only / cpu-hybrid-agent / gpu-hybrid)."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
import math
from typing import Any

from adapters.ocr.cascade.calibration import CalibrationCertificate, ConformalCalibrator
from adapters.ocr.cascade.drift import FamilyECusumMonitor
from adapters.ocr.cascade.evidence import EvidenceBundle, crop_evidence_with_border_check
from adapters.ocr.cascade.grc import ALLOWED_GRC_K
from adapters.ocr.cascade.routing import AdpHtPacer, DisputedRegion, RoutingPlan, plan_voi_mckp
from adapters.ocr.cascade.scoring import infer_cell_stratum, region_confidence
from adapters.ocr.engines.registry import EngineRegistry, EngineRequest, EngineTier
from adapters.providers.billing import USD8Wallet


class CascadeScheme(str, Enum):
    CPU_ONLY = "cpu-only"
    CPU_HYBRID_AGENT = "cpu-hybrid-agent"
    GPU_HYBRID = "gpu-hybrid"


@dataclass(frozen=True)
class CascadePolicy:
    scheme: CascadeScheme = CascadeScheme.CPU_ONLY
    threshold: float = 0.85
    calibrator: ConformalCalibrator | CalibrationCertificate | None = None
    certificates: dict[tuple[str, str], CalibrationCertificate] | None = None
    modality: str = "pdf_scan"
    drift_monitor: FamilyECusumMonitor | None = None
    grc_k: int = 3
    max_escalations_per_page: int = 16
    gpu_available: bool = False
    agent_grant: bool = False
    preferred_gpu_engine: str = "vlm_gpu"
    preferred_agent: str = "agy"
    evidence_dpi: int = 300
    budget_usd8: int | None = None
    streaming_adp_ht: bool = False

    def __post_init__(self) -> None:
        if self.grc_k not in ALLOWED_GRC_K:
            raise ValueError(f"invalid_grc_k:{self.grc_k}")
        values: list[float] = [self.threshold]
        if self.calibrator is not None:
            values.append(float(self.calibrator.effective_lambda if isinstance(self.calibrator, CalibrationCertificate) else self.calibrator.threshold))
        for cert in (self.certificates or {}).values():
            values.append(float(cert.effective_lambda))
        for v in values:
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not 0.0 <= v <= 1.0:
                raise ValueError("invalid_threshold")

    def effective_threshold(self) -> float:
        base = (
            float(self.calibrator.effective_lambda)
            if isinstance(self.calibrator, CalibrationCertificate)
            else (self.calibrator.threshold if self.calibrator is not None else self.threshold)
        )
        if self.drift_monitor is not None and self.drift_monitor.stage == "red":
            return 1.0
        return base

    def scoring_threshold(self) -> float:
        t = self.effective_threshold()
        return math.inf if t >= 1.0 else t

    def resolve_stratum_thresholds(self, stratum: tuple[str, str]) -> tuple[float, float]:
        """Resolve `(lambda_auto, lambda_review)` for `(modality, criticality)` with fail-closed."""
        if self.drift_monitor is not None and self.drift_monitor.stage == "red":
            return (1.0, 1.0)
        if self.certificates is not None:
            cert = self.certificates.get(stratum)
            # Zero fallback to parent stratum on missing or fail-closed certificate.
            if cert is None or cert.status in ("fail_closed", "revoked") or cert.drift_stage == "red":
                return (1.0, 1.0)
            lam_auto = float(cert.effective_lambda)
            lam_rev = min(lam_auto, float(cert.threshold_review))
            return (math.inf if lam_auto >= 1.0 else lam_auto, math.inf if lam_rev >= 1.0 else lam_rev)
        t = self.scoring_threshold()
        return (t, t)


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
            "target_id": self.target_id, "action": self.action, "reason": self.reason,
            "confidence": round(self.confidence, 4), "engine_used": self.engine_used,
            "bundle": self.bundle.to_metadata_dict() if self.bundle is not None else None,
            "gaps": list(self.gaps), "stratum": list(self.stratum) if self.stratum else None,
            "zone": self.zone, "grc_k": self.grc_k,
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
            scheme=self.scheme, page_status=self.page_status, threshold=round(self.threshold, 4),
            summary=self.summary, decisions=[d.to_dict() for d in self.decisions], gaps=list(self.gaps),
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
            "scheme": self.scheme, "algorithm": self.algorithm, "decisions": dict(self.decisions),
            "bundles": list(self.bundles), "wallet_summary": self.wallet_summary,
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
    low = text.lower()
    return any(("а" <= c <= "я") or c == "ё" for c in low) and any("a" <= c <= "z" for c in low)


def _synthesize_ctc_stats(word_confs: list[float]) -> dict[str, float] | None:
    if not word_confs:
        return None
    w_min, w_mean = min(word_confs), sum(word_confs) / len(word_confs)
    p = max(1e-4, min(1.0 - 1e-4, w_mean))
    ent = -(p * math.log(p) + (1.0 - p) * math.log(1.0 - p)) * 2.0
    return {"min_margin": round(max(0.0, min(1.0, 2.0 * w_min - 1.0)), 4), "mean_margin": round(max(0.0, min(1.0, 2.0 * w_mean - 1.0)), 4), "mean_entropy": round(ent, 4), "mean_confidence": round(w_mean, 4)}


def _cell_critic_metadata(cell: dict, word_confs: dict[int, float]) -> dict[str, Any]:
    readings = cell.get("readings") or {}
    confs: list[float] = []
    explicit_ctc: dict[str, Any] | None = None
    mixed = False
    for rk in ([k for k in readings if k != "ocr"] or list(readings)):
        rd = readings.get(rk)
        if not isinstance(rd, dict):
            continue
        if explicit_ctc is None and isinstance(rd.get("ctc_stats"), dict):
            explicit_ctc = dict(rd["ctc_stats"])
        mixed = mixed or _mixed_script(str(rd.get("text") or ""))
        confs.extend(max(0.0, min(1.0, word_confs[w] / 100.0 if word_confs[w] > 1.0 else word_confs[w])) for w in (rd.get("words") or ()) if w in word_confs)
    return {"readings": readings, "word_confidences": confs, "ctc_stats": explicit_ctc if explicit_ctc is not None else _synthesize_ctc_stats(confs), "mixed_script": mixed}


def _build_bundle(
    *, cell: dict, card: dict, page_image, policy: CascadePolicy,
    header: str, footnotes: tuple[str, ...], address_base: dict | None,
) -> EvidenceBundle | None:
    if page_image is None or not cell.get("box"):
        return None
    try:
        png, size, _, border_contact = crop_evidence_with_border_check(page_image, tuple(cell["box"]), dpi=policy.evidence_dpi)
    except Exception:
        return None
    addr = dict(address_base or {})
    addr.update(rows=cell.get("rows"), columns=cell.get("columns"))
    return EvidenceBundle.create(
        address=addr, png_bytes=png, image_size=size, dpi=policy.evidence_dpi,
        pdf_mpt=cell.get("pdf_mpt"), header=header, footnotes=footnotes,
        candidates=tuple(card.get("candidates") or ()), conflict_card=card,
        packing_mode="two_scale_same_turn_cpi" if border_contact else "cell",
        border_ink_contact=border_contact,
    )


class CascadeRouter:
    """Routes OCR regions and disputed cells across local CPU, GPU VLM and agent tiers."""

    def _collect_critic_scores(
        self, records, *, page_image, policy: CascadePolicy,
        registry: EngineRegistry | None, address_base: dict | None,
    ) -> dict[int, float]:
        if registry is None or page_image is None:
            return {}
        critics = registry.available(EngineTier.LOCAL_CRITIC, gpu_available=policy.gpu_available)
        if not critics:
            return {}
        critic = registry.get(critics[0].engine_id)
        if critic is None:
            return {}
        word_confs: dict[int, float] = {}
        for rno, rec in enumerate(records, 1):
            if rec.get("kind") == "word":
                try:
                    word_confs[rno] = float(rec["confidence"])
                except (KeyError, TypeError, ValueError):
                    pass
        scores: dict[int, float] = {}
        w, h = page_image.size
        for idx, _, cell in _cell_records(records):
            box = tuple(cell["box"]) if cell.get("box") else None
            if box is not None:
                if len(box) != 4:
                    continue
                x0, y0, x1, y1 = max(0, min(w, box[0])), max(0, min(h, box[1])), max(0, min(w, box[2])), max(0, min(h, box[3]))
                if x1 <= x0 or y1 <= y0:
                    continue
                box = (x0, y0, x1, y1)
            req = EngineRequest(
                source_sha=str((address_base or {}).get("source_sha", "")),
                page=int((address_base or {}).get("page", 1)), crop_box=box, dpi=policy.evidence_dpi,
                matrix=None, image=page_image.crop(box) if box else page_image,
                address=dict(address_base or {}, rows=cell.get("rows"), columns=cell.get("columns")),
                metadata=_cell_critic_metadata(cell, word_confs),
            )
            res = critic.run(req)
            if res.status == "OK":
                scores[idx] = res.confidence
        return scores

    def _route_escalated_cell(
        self, target_id: str, card: dict, bundle: EvidenceBundle | None,
        *, cell: dict, stratum: tuple[str, str], policy: CascadePolicy,
        registry: EngineRegistry | None, page_image, address_base: dict | None,
        page_gaps: list[str],
    ) -> CascadeDecision:
        conf = float(card["confidence"])
        is_crit_mismatch = card.get("kind") == "arithmetic_mismatch" and stratum[1] == "critical_numeric"
        agent_grc_k = 3 if is_crit_mismatch else 1
        if policy.scheme == CascadeScheme.CPU_ONLY:
            return CascadeDecision(target_id, "gap", "cpu_only_unresolved", conf, bundle=bundle,
                                   gaps=("cpu_only_unresolved",), stratum=stratum, zone="escalate", grc_k=1)
        if policy.scheme == CascadeScheme.GPU_HYBRID:
            gpu_engine = registry.get(policy.preferred_gpu_engine) if registry is not None else None
            if gpu_engine is not None and (not gpu_engine.spec.enabled or gpu_engine.spec.tier is not EngineTier.GPU_VLM):
                gpu_engine = None
            gpu_gap: str | None = "gpu_unavailable" if (gpu_engine is None or not policy.gpu_available) else None
            if gpu_gap is None and gpu_engine is not None:
                req = EngineRequest(
                    source_sha=str((address_base or {}).get("source_sha", "")),
                    page=int((address_base or {}).get("page", 1)),
                    crop_box=tuple(cell["box"]) if cell.get("box") else None,
                    dpi=policy.evidence_dpi, matrix=None, image=page_image,
                    address=bundle.address if bundle else address_base,
                )
                res = gpu_engine.run(req)
                if res.status == "OK":
                    return CascadeDecision(target_id, "escalate_gpu", "gpu_vlm_checked", conf,
                                           engine_used=gpu_engine.spec.engine_id, bundle=bundle,
                                           stratum=stratum, zone="escalate", grc_k=policy.grc_k)
                gpu_gap = "gpu_unavailable" if res.status == "GPU_UNAVAILABLE" else res.status.lower()
            if gpu_gap and gpu_gap not in page_gaps:
                page_gaps.append(gpu_gap)
            if policy.agent_grant:
                return CascadeDecision(target_id, "escalate_agent", f"{gpu_gap}_fallback_agent", conf,
                                       engine_used=policy.preferred_agent, bundle=bundle,
                                       gaps=(gpu_gap,) if gpu_gap else (), stratum=stratum,
                                       zone="escalate", grc_k=agent_grc_k)
            return CascadeDecision(target_id, "gap", gpu_gap or "gpu_unavailable", conf, bundle=bundle,
                                   gaps=(gpu_gap,) if gpu_gap else (), stratum=stratum, zone="escalate", grc_k=1)
        if policy.agent_grant:
            return CascadeDecision(target_id, "escalate_agent", "disputed_tail_to_agent", conf,
                                   engine_used=policy.preferred_agent, bundle=bundle,
                                   stratum=stratum, zone="escalate", grc_k=agent_grc_k)
        return CascadeDecision(target_id, "gap", "agent_denied", conf, bundle=bundle,
                               gaps=("agent_denied",), stratum=stratum, zone="escalate", grc_k=1)

    def route_page(
        self, records, *, page_image=None, policy: CascadePolicy,
        registry: EngineRegistry | None = None, document_footnotes: tuple[str, ...] = (),
        table_headers: dict[int, str] | None = None, address_base: dict | None = None,
        critic_scores: dict[int, float] | None = None,
        drift_features_by_cell: dict[int, dict[str, float]] | None = None,
        arithmetic_checks: dict[int, str] | None = None,
    ) -> CascadeReport:
        threshold = policy.effective_threshold()
        scoring = policy.scoring_threshold()
        resolved_critic = critic_scores if critic_scores is not None else (
            self._collect_critic_scores(records, page_image=page_image, policy=policy, registry=registry, address_base=address_base) or None
        )
        stratum_map: dict[tuple[str, str], tuple[float, float]] | None = None
        if policy.certificates is not None:
            strata_seen = {infer_cell_stratum(c, modality=policy.modality) for _, _, c in _cell_records(records)}
            stratum_map = {st: policy.resolve_stratum_thresholds(st) for st in strata_seen}
        summary = region_confidence(
            records, arithmetic_checks=arithmetic_checks, critic_scores=resolved_critic,
            drift_features_by_cell=drift_features_by_cell, threshold=scoring,
            stratum_thresholds=stratum_map, modality=policy.modality,
        )
        page_status = summary["status"]
        page_gaps: list[str] = []
        if page_status in ("EMPTY_RENDER", "RENDER_FAILED", "OCR_EMPTY"):
            reason = page_status.lower()
            return CascadeReport(policy.scheme.value, page_status, threshold, summary, (CascadeDecision("page", "gap", reason, 0.0, gaps=(reason,)),), (reason,))
        if page_status == "NATIVE_ONLY":
            return CascadeReport(policy.scheme.value, page_status, threshold, summary, (CascadeDecision("page", "accept_local", "native_text_only", 1.0, zone="auto_accept"),))

        cells_by_row = {row_no: (idx, cell) for idx, row_no, cell in _cell_records(records)}
        cards_by_row = {c["address"]["row"]: c for c in summary["conflict_cards"] if c.get("address") and "row" in c["address"]}
        decisions: list[CascadeDecision] = []
        escalated = 0
        for row_no, (idx, cell) in sorted(cells_by_row.items()):
            target_id = f"cell-{idx}"
            stratum = infer_cell_stratum(cell, modality=policy.modality)
            card = cards_by_row.get(row_no)
            if card is None:
                conf = float(cell.get("confidence", summary.get("mean_cell_confidence") or threshold))
                decisions.append(CascadeDecision(target_id, "accept_local", "high_confidence", conf, stratum=stratum, zone="auto_accept"))
                continue
            if card.get("zone") == "review_local":
                decisions.append(CascadeDecision(target_id, "review_local", "local_review_band", float(card["confidence"]), stratum=stratum, zone="review_local"))
                continue
            if escalated >= policy.max_escalations_per_page:
                decisions.append(CascadeDecision(target_id, "gap", "escalation_budget", float(card["confidence"]), gaps=("escalation_budget",), stratum=stratum, zone="escalate"))
                continue
            bundle = _build_bundle(
                cell=cell, card=card, page_image=page_image, policy=policy,
                header=(table_headers or {}).get(idx, ""), footnotes=document_footnotes, address_base=address_base,
            )
            decisions.append(self._route_escalated_cell(
                target_id, card, bundle, cell=cell, stratum=stratum, policy=policy,
                registry=registry, page_image=page_image, address_base=address_base, page_gaps=page_gaps,
            ))
            escalated += 1

        if not cells_by_row:
            if scoring < math.inf and summary["page_confidence"] > scoring and not summary["layer_conflicts"]:
                decisions.append(CascadeDecision("page", "accept_local", "page_confident", summary["page_confidence"], zone="auto_accept"))
            elif policy.scheme == CascadeScheme.GPU_HYBRID and not policy.gpu_available:
                if "gpu_unavailable" not in page_gaps:
                    page_gaps.append("gpu_unavailable")
                if policy.agent_grant:
                    decisions.append(CascadeDecision("page", "escalate_agent", "gpu_unavailable_fallback_agent", summary["page_confidence"], engine_used=policy.preferred_agent, gaps=("gpu_unavailable",), zone="escalate"))
                else:
                    decisions.append(CascadeDecision("page", "gap", "gpu_unavailable", summary["page_confidence"], gaps=("gpu_unavailable",), zone="escalate"))
            elif policy.scheme != CascadeScheme.CPU_ONLY and policy.agent_grant:
                decisions.append(CascadeDecision("page", "escalate_agent", "page_low_confidence", summary["page_confidence"], engine_used=policy.preferred_agent, zone="escalate"))
            else:
                decisions.append(CascadeDecision("page", "gap", "page_low_confidence", summary["page_confidence"], gaps=("page_low_confidence",), zone="escalate"))

        return CascadeReport(policy.scheme.value, page_status, threshold, summary, tuple(decisions), tuple(page_gaps))

    def _allowed_routing_actions(self, policy: CascadePolicy) -> tuple[str, ...]:
        if policy.scheme == CascadeScheme.CPU_ONLY:
            return ()
        actions: list[str] = []
        if policy.scheme == CascadeScheme.GPU_HYBRID and policy.gpu_available:
            actions.append("gpu_vlm")
        if policy.agent_grant:
            actions.extend(["contact_sheet_cheap", "two_scale_strong"])
        return tuple(actions)

    def route_document(self, regions: list[DisputedRegion], *, policy: CascadePolicy, wallet: USD8Wallet | None = None) -> DocumentCascadeReport:
        """Route disputed regions across an entire document via 2-Pass VoI-MCKP or ADP-HT."""
        doc_wallet = wallet if wallet is not None else USD8Wallet(policy.budget_usd8 or 0)
        allowed = self._allowed_routing_actions(policy)
        gaps = ("gpu_unavailable",) if (policy.scheme == CascadeScheme.GPU_HYBRID and not policy.gpu_available) else ()
        if policy.streaming_adp_ht:
            pacer = AdpHtPacer(doc_wallet, expected_regions=max(1, len(regions)), allowed_actions=allowed)
            return DocumentCascadeReport(policy.scheme.value, "adp_ht_streaming", {r.target_id: pacer.route_one(r) for r in regions}, (), doc_wallet.summary(), gaps=gaps)
        plan: RoutingPlan = plan_voi_mckp(regions, doc_wallet, allowed_actions=allowed)
        return DocumentCascadeReport(policy.scheme.value, plan.algorithm, plan.decisions, plan.bundles, plan.wallet_summary, plan.total_expected_loss, gaps)

    def plan_math_probes(self, audit_report, *, max_probes: int = 8) -> tuple[dict[str, Any], ...]:
        """Return top VoI-ranked probe metadata from a MathAuditReport without mutating L1."""
        return tuple(p.to_dict() for p in audit_report.l3_probe_queue[:max_probes])
