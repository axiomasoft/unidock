"""Hybrid cascade executor dispatching only disputed tails to direct AGY/Codex CLI adapters."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from adapters.ocr.cascade.cascade import CascadeDecision, CascadePolicy, CascadeReport, CascadeRouter
from adapters.ocr.engines.registry import EngineRegistry, EngineResult
from adapters.providers.transports.cli_live import DirectCliAdapter


@dataclass(frozen=True)
class AgentAttemptRecord:
    target_id: str
    route: str
    status: str
    bundle_id: str | None
    latency_ms: int
    answer: dict[str, Any] | None = None
    gaps: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_id": self.target_id,
            "route": self.route,
            "status": self.status,
            "bundle_id": self.bundle_id,
            "latency_ms": self.latency_ms,
            "answer": self.answer,
            "gaps": list(self.gaps),
        }


@dataclass(frozen=True)
class HybridExecutionReport:
    cascade: CascadeReport
    decisions: tuple[CascadeDecision, ...]
    attempts: tuple[AgentAttemptRecord, ...] = field(default_factory=tuple)
    escalations_sent: int = 0
    escalations_resolved: int = 0
    escalations_failed: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "scheme": self.cascade.scheme,
            "page_status": self.cascade.page_status,
            "threshold": round(self.cascade.threshold, 4),
            "escalations_sent": self.escalations_sent,
            "escalations_resolved": self.escalations_resolved,
            "escalations_failed": self.escalations_failed,
            "attempts": [a.to_dict() for a in self.attempts],
            "decisions": [d.to_dict() for d in self.decisions],
            "gaps": list(self.cascade.gaps),
        }


class HybridCascadeExecutor:
    """Runs CascadeRouter and escalates only `escalate_agent` decisions to direct CLI adapters."""

    def __init__(
        self,
        *,
        router: CascadeRouter | None = None,
        agents: dict[str, DirectCliAdapter] | None = None,
        max_agent_calls_per_page: int = 16,
    ) -> None:
        self.router = router or CascadeRouter()
        self.agents = dict(agents or {})
        self.max_agent_calls_per_page = max_agent_calls_per_page

    def execute_page(
        self,
        records,
        *,
        page_image=None,
        policy: CascadePolicy,
        registry: EngineRegistry | None = None,
        document_footnotes: tuple[str, ...] = (),
        table_headers: dict[int, str] | None = None,
        address_base: dict[str, Any] | None = None,
        critic_scores: dict[int, float] | None = None,
    ) -> HybridExecutionReport:
        cascade = self.router.route_page(
            records,
            page_image=page_image,
            policy=policy,
            registry=registry,
            document_footnotes=document_footnotes,
            table_headers=table_headers,
            address_base=address_base,
            critic_scores=critic_scores,
        )
        final_decisions: list[CascadeDecision] = []
        attempts: list[AgentAttemptRecord] = []
        sent = 0
        resolved = 0
        failed = 0

        for dec in cascade.decisions:
            if dec.action != "escalate_agent":
                final_decisions.append(dec)
                continue
            if sent >= self.max_agent_calls_per_page:
                failed += 1
                final_decisions.append(
                    CascadeDecision(
                        dec.target_id,
                        "gap",
                        "page_agent_quota_exceeded",
                        dec.confidence,
                        engine_used=dec.engine_used,
                        bundle=dec.bundle,
                        gaps=dec.gaps + ("page_agent_quota_exceeded",),
                    )
                )
                continue
            route = dec.engine_used or policy.preferred_agent
            adapter = self.agents.get(route)
            if adapter is None or dec.bundle is None:
                gap = "agent_adapter_missing" if adapter is None else "missing_evidence_bundle"
                failed += 1
                final_decisions.append(
                    CascadeDecision(
                        dec.target_id,
                        "gap",
                        gap,
                        dec.confidence,
                        engine_used=route,
                        bundle=dec.bundle,
                        gaps=dec.gaps + (gap,),
                    )
                )
                continue

            sent += 1
            res: EngineResult = adapter.run_bundle(dec.bundle)
            meta = res.observations[0] if res.observations else {}
            answer = meta.get("answer") if res.status == "OK" else None
            attempts.append(
                AgentAttemptRecord(
                    target_id=dec.target_id,
                    route=route,
                    status=res.status,
                    bundle_id=dec.bundle.bundle_id,
                    latency_ms=res.elapsed_ms,
                    answer=answer,
                    gaps=res.gaps,
                )
            )
            if res.status == "OK":
                resolved += 1
                final_decisions.append(
                    CascadeDecision(
                        dec.target_id,
                        "escalate_agent",
                        "agent_resolved",
                        res.confidence,
                        engine_used=route,
                        bundle=dec.bundle,
                        gaps=dec.gaps,
                    )
                )
            else:
                failed += 1
                final_decisions.append(
                    CascadeDecision(
                        dec.target_id,
                        "gap",
                        res.status.lower(),
                        dec.confidence,
                        engine_used=route,
                        bundle=dec.bundle,
                        gaps=dec.gaps + res.gaps,
                    )
                )

        return HybridExecutionReport(
            cascade=cascade,
            decisions=tuple(final_decisions),
            attempts=tuple(attempts),
            escalations_sent=sent,
            escalations_resolved=resolved,
            escalations_failed=failed,
        )
