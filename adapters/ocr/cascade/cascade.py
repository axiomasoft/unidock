"""5-level hybrid verification cascade router (cpu-only / cpu-hybrid-agent / gpu-hybrid)."""
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
import math
from typing import Any

from adapters.ocr.cascade.confidence import ConformalCalibrator, region_confidence
from adapters.ocr.cascade.evidence import EvidenceBundle, crop_evidence_with_border_check
from adapters.ocr.cascade.routing import AdpHtPacer, DisputedRegion, RoutingPlan, plan_voi_mckp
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
    calibrator: ConformalCalibrator | None = None
    max_escalations_per_page: int = 16
    gpu_available: bool = False
    agent_grant: bool = False
    preferred_gpu_engine: str = "vlm_gpu"
    preferred_agent: str = "agy"
    evidence_dpi: int = 300
    budget_usd8: int | None = None
    streaming_adp_ht: bool = False

    def __post_init__(self) -> None:
        values = [self.threshold] + ([self.calibrator.threshold] if self.calibrator is not None else [])
        for v in values:
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not 0.0 <= v <= 1.0:
                raise ValueError("invalid_threshold")

    def effective_threshold(self) -> float:
        return self.calibrator.threshold if self.calibrator is not None else self.threshold

    def scoring_threshold(self) -> float:
        # Mirrors ConformalCalibrator.should_accept(): lambda >= 1.0 rejects everything.
        t = self.effective_threshold()
        return math.inf if t >= 1.0 else t


@dataclass(frozen=True)
class CascadeDecision:
    target_id: str
    action: str  # "accept_local" | "escalate_gpu" | "escalate_agent" | "gap"
    reason: str
    confidence: float
    engine_used: str | None = None
    bundle: EvidenceBundle | None = None
    gaps: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return dict(
            target_id=self.target_id,
            action=self.action,
            reason=self.reason,
            confidence=round(self.confidence, 4),
            engine_used=self.engine_used,
            bundle=self.bundle.to_metadata_dict() if self.bundle is not None else None,
            gaps=list(self.gaps),
        )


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
    candidates = tuple(card.get("candidates") or ())
    return EvidenceBundle.create(
        address=addr,
        png_bytes=png,
        image_size=size,
        dpi=policy.evidence_dpi,
        pdf_mpt=cell.get("pdf_mpt"),
        header=header,
        footnotes=footnotes,
        candidates=candidates,
        conflict_card=card,
        packing_mode="two_scale_same_turn_cpi" if border_contact else "cell",
        border_ink_contact=border_contact,
    )


class CascadeRouter:
    """Routes OCR regions and disputed cells across local CPU, GPU VLM and agent tiers."""

    def _collect_critic_scores(
        self,
        records,
        *,
        page_image,
        policy: CascadePolicy,
        registry: EngineRegistry | None,
        address_base: dict | None,
    ) -> dict[int, float]:
        if registry is None or page_image is None:
            return {}
        critics = registry.available(EngineTier.LOCAL_CRITIC, gpu_available=policy.gpu_available)
        if not critics:
            return {}
        critic = registry.get(critics[0].engine_id)
        if critic is None:
            return {}
        scores: dict[int, float] = {}
        for idx, _, cell in _cell_records(records):
            box = tuple(cell["box"]) if cell.get("box") else None
            if box is not None:
                if len(box) != 4:
                    continue
                x0, y0, x1, y1 = box
                w, h = page_image.size
                x0 = max(0, min(w, x0))
                y0 = max(0, min(h, y0))
                x1 = max(0, min(w, x1))
                y1 = max(0, min(h, y1))
                if x1 <= x0 or y1 <= y0:
                    continue
                box = (x0, y0, x1, y1)
            req = EngineRequest(
                source_sha=str((address_base or {}).get("source_sha", "")),
                page=int((address_base or {}).get("page", 1)),
                crop_box=box,
                dpi=policy.evidence_dpi,
                matrix=None,
                image=page_image.crop(box) if box else page_image,
                address=dict(address_base or {}, rows=cell.get("rows"), columns=cell.get("columns")),
                metadata={"readings": cell.get("readings") or {}},
            )
            res = critic.run(req)
            if res.status == "OK":
                scores[idx] = res.confidence
        return scores

    def route_page(
        self,
        records,
        *,
        page_image=None,
        policy: CascadePolicy,
        registry: EngineRegistry | None = None,
        document_footnotes: tuple[str, ...] = (),
        table_headers: dict[int, str] | None = None,
        address_base: dict | None = None,
        critic_scores: dict[int, float] | None = None,
    ) -> CascadeReport:
        threshold = policy.effective_threshold()
        scoring = policy.scoring_threshold()
        resolved_critic = critic_scores
        if resolved_critic is None:
            resolved_critic = self._collect_critic_scores(
                records,
                page_image=page_image,
                policy=policy,
                registry=registry,
                address_base=address_base,
            ) or None
        summary = region_confidence(records, critic_scores=resolved_critic, threshold=scoring)
        page_status = summary["status"]
        page_gaps: list[str] = []

        # Level 0: handle terminal non-OCR page states explicitly without silent skipping.
        if page_status in ("EMPTY_RENDER", "RENDER_FAILED", "OCR_EMPTY"):
            reason = page_status.lower()
            decision = CascadeDecision("page", "gap", reason, 0.0, gaps=(reason,))
            return CascadeReport(policy.scheme.value, page_status, threshold, summary, (decision,), (reason,))
        if page_status == "NATIVE_ONLY":
            decision = CascadeDecision("page", "accept_local", "native_text_only", 1.0)
            return CascadeReport(policy.scheme.value, page_status, threshold, summary, (decision,))

        cells_by_row = {row_no: (idx, cell) for idx, row_no, cell in _cell_records(records)}
        cards_by_row = {
            card["address"]["row"]: card
            for card in summary["conflict_cards"]
            if card.get("address") and "row" in card["address"]
        }

        decisions: list[CascadeDecision] = []
        escalated = 0
        for row_no, (idx, cell) in sorted(cells_by_row.items()):
            target_id = f"cell-{idx}"
            card = cards_by_row.get(row_no)
            if card is None:
                conf = float(cell.get("confidence", summary.get("mean_cell_confidence") or threshold))
                decisions.append(CascadeDecision(target_id, "accept_local", "high_confidence", conf))
                continue

            if escalated >= policy.max_escalations_per_page:
                decisions.append(
                    CascadeDecision(
                        target_id,
                        "gap",
                        "escalation_budget",
                        float(card["confidence"]),
                        gaps=("escalation_budget",),
                    )
                )
                continue

            header = (table_headers or {}).get(idx, "")
            bundle = _build_bundle(
                cell=cell,
                card=card,
                page_image=page_image,
                policy=policy,
                header=header,
                footnotes=document_footnotes,
                address_base=address_base,
            )

            if policy.scheme == CascadeScheme.CPU_ONLY:
                decisions.append(
                    CascadeDecision(
                        target_id,
                        "gap",
                        "cpu_only_unresolved",
                        float(card["confidence"]),
                        bundle=bundle,
                        gaps=("cpu_only_unresolved",),
                    )
                )
                escalated += 1
                continue

            if policy.scheme == CascadeScheme.GPU_HYBRID:
                gpu_engine = registry.get(policy.preferred_gpu_engine) if registry is not None else None
                if gpu_engine is not None and (
                    not gpu_engine.spec.enabled or gpu_engine.spec.tier is not EngineTier.GPU_VLM
                ):
                    gpu_engine = None
                gpu_gap: str | None = None
                if gpu_engine is None:
                    gpu_gap = "gpu_unavailable"
                elif not policy.gpu_available:
                    gpu_gap = "gpu_unavailable"
                else:
                    req = EngineRequest(
                        source_sha=str((address_base or {}).get("source_sha", "")),
                        page=int((address_base or {}).get("page", 1)),
                        crop_box=tuple(cell["box"]) if cell.get("box") else None,
                        dpi=policy.evidence_dpi,
                        matrix=None,
                        image=page_image,
                        address=bundle.address if bundle else address_base,
                    )
                    res = gpu_engine.run(req)
                    if res.status == "OK":
                        decisions.append(
                            CascadeDecision(
                                target_id,
                                "escalate_gpu",
                                "gpu_vlm_checked",
                                float(card["confidence"]),
                                engine_used=gpu_engine.spec.engine_id,
                                bundle=bundle,
                            )
                        )
                        escalated += 1
                        continue
                    gpu_gap = "gpu_unavailable" if res.status == "GPU_UNAVAILABLE" else res.status.lower()

                if gpu_gap and gpu_gap not in page_gaps:
                    page_gaps.append(gpu_gap)
                if policy.agent_grant:
                    decisions.append(
                        CascadeDecision(
                            target_id,
                            "escalate_agent",
                            f"{gpu_gap}_fallback_agent",
                            float(card["confidence"]),
                            engine_used=policy.preferred_agent,
                            bundle=bundle,
                            gaps=(gpu_gap,) if gpu_gap else (),
                        )
                    )
                else:
                    decisions.append(
                        CascadeDecision(
                            target_id,
                            "gap",
                            gpu_gap or "gpu_unavailable",
                            float(card["confidence"]),
                            bundle=bundle,
                            gaps=(gpu_gap,) if gpu_gap else (),
                        )
                    )
                escalated += 1
                continue

            # CPU_HYBRID_AGENT
            if policy.agent_grant:
                decisions.append(
                    CascadeDecision(
                        target_id,
                        "escalate_agent",
                        "disputed_tail_to_agent",
                        float(card["confidence"]),
                        engine_used=policy.preferred_agent,
                        bundle=bundle,
                    )
                )
            else:
                decisions.append(
                    CascadeDecision(
                        target_id,
                        "gap",
                        "agent_denied",
                        float(card["confidence"]),
                        bundle=bundle,
                        gaps=("agent_denied",),
                    )
                )
            escalated += 1

        if not cells_by_row:
            if summary["page_confidence"] >= scoring and not summary["layer_conflicts"]:
                decisions.append(CascadeDecision("page", "accept_local", "page_confident", summary["page_confidence"]))
            elif policy.scheme == CascadeScheme.GPU_HYBRID and not policy.gpu_available:
                if "gpu_unavailable" not in page_gaps:
                    page_gaps.append("gpu_unavailable")
                if policy.agent_grant:
                    decisions.append(
                        CascadeDecision(
                            "page",
                            "escalate_agent",
                            "gpu_unavailable_fallback_agent",
                            summary["page_confidence"],
                            engine_used=policy.preferred_agent,
                            gaps=("gpu_unavailable",),
                        )
                    )
                else:
                    decisions.append(
                        CascadeDecision(
                            "page",
                            "gap",
                            "gpu_unavailable",
                            summary["page_confidence"],
                            gaps=("gpu_unavailable",),
                        )
                    )
            elif policy.scheme != CascadeScheme.CPU_ONLY and policy.agent_grant:
                decisions.append(
                    CascadeDecision(
                        "page",
                        "escalate_agent",
                        "page_low_confidence",
                        summary["page_confidence"],
                        engine_used=policy.preferred_agent,
                    )
                )
            else:
                decisions.append(
                    CascadeDecision(
                        "page",
                        "gap",
                        "page_low_confidence",
                        summary["page_confidence"],
                        gaps=("page_low_confidence",),
                    )
                )

        return CascadeReport(
            scheme=policy.scheme.value,
            page_status=page_status,
            threshold=threshold,
            summary=summary,
            decisions=tuple(decisions),
            gaps=tuple(page_gaps),
        )

    def _allowed_routing_actions(self, policy: CascadePolicy) -> tuple[str, ...]:
        if policy.scheme == CascadeScheme.CPU_ONLY:
            return ()
        actions: list[str] = []
        if policy.scheme == CascadeScheme.GPU_HYBRID and policy.gpu_available:
            actions.append("gpu_vlm")
        if policy.agent_grant:
            actions.extend(["contact_sheet_cheap", "two_scale_strong"])
        return tuple(actions)

    def route_document(
        self,
        regions: list[DisputedRegion],
        *,
        policy: CascadePolicy,
        wallet: USD8Wallet | None = None,
    ) -> DocumentCascadeReport:
        """Route disputed regions across an entire document via 2-Pass VoI-MCKP or ADP-HT."""
        doc_wallet = wallet if wallet is not None else USD8Wallet(policy.budget_usd8 or 0)
        allowed = self._allowed_routing_actions(policy)
        gaps: list[str] = []
        if policy.scheme == CascadeScheme.GPU_HYBRID and not policy.gpu_available:
            gaps.append("gpu_unavailable")

        if policy.streaming_adp_ht:
            pacer = AdpHtPacer(doc_wallet, expected_regions=max(1, len(regions)), allowed_actions=allowed)
            decisions = {r.target_id: pacer.route_one(r) for r in regions}
            return DocumentCascadeReport(
                scheme=policy.scheme.value,
                algorithm="adp_ht_streaming",
                decisions=decisions,
                bundles=(),
                wallet_summary=doc_wallet.summary(),
                gaps=tuple(gaps),
            )

        plan: RoutingPlan = plan_voi_mckp(regions, doc_wallet, allowed_actions=allowed)
        return DocumentCascadeReport(
            scheme=policy.scheme.value,
            algorithm=plan.algorithm,
            decisions=plan.decisions,
            bundles=plan.bundles,
            wallet_summary=plan.wallet_summary,
            total_expected_loss=plan.total_expected_loss,
            gaps=tuple(gaps),
        )

    def plan_math_probes(self, audit_report, *, max_probes: int = 8) -> tuple[dict[str, Any], ...]:
        """Return top VoI-ranked probe metadata from a MathAuditReport without mutating L1."""
        return tuple(p.to_dict() for p in audit_report.l3_probe_queue[:max_probes])
