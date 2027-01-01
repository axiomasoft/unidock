"""Composable PromotionGate chain and persisted OffloadRolloutManager state."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from tools.learning import repro
from tools.learning.amendments import load_workspace_state, save_workspace_state
from tools.learning.contracts import GateReceipt, PromotionDecision, TrainingSpec
from tools.learning.domain_gap import evaluate_domain_gap_gate
from tools.learning.offload import (
    DEFAULT_FWER_ALPHA,
    DEFAULT_MIN_CLASS_N_EFF,
    ClassEvalSample,
    HolmBonferroniReport,
    OffloadRolloutManager,
    holm_bonferroni_gate,
)
from tools.learning.readiness import evaluate_canary_non_forgetting, evaluate_readiness

__all__ = [
    "CanaryNonForgettingGate",
    "DomainGapGate",
    "OffloadHolmBonferroniGate",
    "PersistedRolloutManager",
    "PromotionContext",
    "PromotionGate",
    "PromotionGateChain",
    "ReadinessGate",
    "ReproGate",
    "default_promotion_chain",
]


@dataclass(frozen=True)
class PromotionContext:
    """Inputs evaluated sequentially by a `PromotionGateChain`."""

    model_family: str
    workspace: Path
    candidate_version: str | None
    stable_version: str | None
    spec: TrainingSpec | None = None
    env_dir: Path | None = None
    require_python_pins: bool = False
    repro_report: Mapping[str, Any] | None = None
    readiness_rows: Sequence[Mapping[str, Any]] | None = None
    synthetic_count: int = 0
    domain_gap_inputs: Mapping[str, Any] | None = None
    canary_inputs: Mapping[str, Any] | None = None
    offload_samples: Sequence[ClassEvalSample] | None = None
    offload_summary: Mapping[str, Any] | None = None
    fwer_alpha: float = DEFAULT_FWER_ALPHA
    min_n_eff: float = DEFAULT_MIN_CLASS_N_EFF
    gate_flags: Mapping[str, Any] = field(default_factory=dict)


class PromotionGate(Protocol):
    name: str

    def evaluate(self, ctx: PromotionContext) -> GateReceipt: ...


class ReadinessGate:
    """Verify Readiness Gate minimums (Kish DEFF, n_eff, family count) for `ctx.model_family`."""

    name = "readiness"

    def evaluate(self, ctx: PromotionContext) -> GateReceipt:
        required = bool(ctx.gate_flags.get("require_readiness", False))
        if ctx.readiness_rows is None:
            if required:
                return GateReceipt(self.name, False, True, ("missing_readiness_rows",))
            return GateReceipt(self.name, True, False, (), {"skipped": True})
        res = evaluate_readiness(ctx.model_family, ctx.readiness_rows, synthetic_count=ctx.synthetic_count)
        return GateReceipt(self.name, res.ready, True, res.reasons, res.to_dict())


class ReproGate:
    """Verify learning manifests, paddle manifests, bwrap, and pinned python environment."""

    name = "repro"

    def evaluate(self, ctx: PromotionContext) -> GateReceipt:
        required = bool(ctx.gate_flags.get("require_repro", True))
        if not required:
            return GateReceipt(self.name, True, False, (), {"skipped": True})
        rep = (
            dict(ctx.repro_report)
            if ctx.repro_report is not None
            else repro.verify_reproducibility(env_dir=ctx.env_dir, require_python_pins=ctx.require_python_pins)
        )
        ok = bool(rep.get("ok", False))
        reasons = () if ok else ("reproducibility_check_failed",)
        return GateReceipt(self.name, ok, True, reasons, rep)


class DomainGapGate:
    """Verify synthetic-to-development Domain Gap (KID, RBF MMD^2, C2ST AUROC)."""

    name = "domain_gap"

    def evaluate(self, ctx: PromotionContext) -> GateReceipt:
        required = bool(ctx.gate_flags.get("require_domain_gap", False))
        if ctx.domain_gap_inputs is None:
            if required:
                return GateReceipt(self.name, False, True, ("missing_domain_gap_inputs",))
            return GateReceipt(self.name, True, False, (), {"skipped": True})
        inp = ctx.domain_gap_inputs
        rep = evaluate_domain_gap_gate(
            inp["synthetic_images"],
            inp["dev_images"],
            inp["dev_origins"],
            dinov2_session=inp.get("dinov2_session"),
        )
        reasons = () if rep.passed else (f"domain_gap_{rep.status.lower()}:c2st={rep.c2st_auroc}",)
        return GateReceipt(self.name, rep.passed, True, reasons, rep.to_dict())


class CanaryNonForgettingGate:
    """Verify canary CER non-forgetting (<= 0.2 pp degradation, >= 200 canary lines)."""

    name = "canary_non_forgetting"

    def evaluate(self, ctx: PromotionContext) -> GateReceipt:
        required = bool(ctx.gate_flags.get("require_canary", False))
        if ctx.canary_inputs is None:
            if required:
                return GateReceipt(self.name, False, True, ("missing_canary_inputs",))
            return GateReceipt(self.name, True, False, (), {"skipped": True})
        inp = ctx.canary_inputs
        res = evaluate_canary_non_forgetting(
            float(inp["baseline_cer"]),
            float(inp["tuned_cer"]),
            canary_lines=int(inp.get("canary_lines", inp.get("lines", 200))),
        )
        reasons = () if res.passed else (res.reason or "canary_failed",)
        return GateReceipt(self.name, res.passed, True, reasons, dict(res.__dict__))


class OffloadHolmBonferroniGate:
    """Verify Gradual Offloading via Holm-Bonferroni across 5 protected classes or cascade summary."""

    name = "offload_holm_bonferroni"

    def evaluate(self, ctx: PromotionContext) -> GateReceipt:
        required = bool(ctx.gate_flags.get("require_offload", True))
        if ctx.offload_samples is not None:
            rep = holm_bonferroni_gate(
                ctx.offload_samples,
                fwer_alpha=ctx.fwer_alpha,
                min_n_eff=ctx.min_n_eff,
            )
            return GateReceipt(self.name, rep.admitted, True, rep.blocking_reasons, rep.to_dict())
        if ctx.offload_summary is not None:
            admitted = bool(ctx.offload_summary.get("admitted", False))
            raw_reason = str(ctx.offload_summary.get("reason") or "").strip()
            reasons = () if admitted else ((raw_reason,) if raw_reason else ("offloading_not_admitted",))
            return GateReceipt(self.name, admitted, True, reasons, dict(ctx.offload_summary))
        if required:
            return GateReceipt(self.name, False, True, ("missing_offload_evaluation",))
        return GateReceipt(self.name, True, False, (), {"skipped": True})


class PersistedRolloutManager:
    """`OffloadRolloutManager` persisted into `workspace/state.json['rollouts'][model_family]`."""

    def __init__(self, workspace: Path | str, model_family: str, manager: OffloadRolloutManager) -> None:
        self.workspace = Path(workspace)
        self.model_family = model_family
        self.manager = manager

    @classmethod
    def load(
        cls,
        workspace: Path | str,
        model_family: str,
        *,
        candidate_sha: str,
        stable_sha: str | None = None,
    ) -> PersistedRolloutManager:
        state = load_workspace_state(workspace)
        raw = (state.get("rollouts") or {}).get(model_family)
        mgr = OffloadRolloutManager(candidate_sha=candidate_sha, stable_sha=stable_sha)
        if (
            isinstance(raw, Mapping)
            and raw.get("candidate_sha") == candidate_sha
            and raw.get("stable_sha") == stable_sha
        ):
            stage = str(raw.get("stage") or "shadow")
            if stage in ("shadow", "canary_5", "canary_20", "promoted", "rolled_back"):
                mgr.stage = stage
                raw_active = raw.get("active_sha")
                mgr.active_sha = str(raw_active) if raw_active else stable_sha
        return cls(workspace, model_family, mgr)

    def save(self) -> dict[str, Any]:
        state = load_workspace_state(self.workspace)
        rollouts = dict(state.get("rollouts") or {})
        entry = {
            "candidate_sha": self.manager.candidate_sha,
            "stable_sha": self.manager.stable_sha,
            "stage": self.manager.stage,
            "canary_percent": self.manager.canary_percent(),
            "active_sha": self.manager.active_sha,
        }
        rollouts[self.model_family] = entry
        state["rollouts"] = rollouts
        save_workspace_state(self.workspace, state)
        return entry

    def advance(self, gate_report: HolmBonferroniReport) -> dict[str, Any]:
        self.manager.advance(gate_report)
        return self.save()

    def verify_or_rollback(self, observed_sha: str, *, regression_detected: bool = False) -> dict[str, Any]:
        res = self.manager.verify_or_rollback(observed_sha, regression_detected=regression_detected)
        self.save()
        return res


class PromotionGateChain:
    """Execute an ordered sequence of `PromotionGate` checks and emit a `PromotionDecision`."""

    def __init__(self, gates: Sequence[PromotionGate]) -> None:
        self.gates = tuple(gates)

    def evaluate(
        self,
        ctx: PromotionContext,
        *,
        advance_rollout: bool = False,
    ) -> PromotionDecision:
        receipts = tuple(gate.evaluate(ctx) for gate in self.gates)
        blocking = tuple(
            reason
            for rec in receipts
            if rec.blocking and not rec.passed
            for reason in (rec.reasons or (f"{rec.gate_name}_failed",))
        )
        all_passed = not blocking
        cand = ctx.candidate_version or ""
        stable: str | None = ctx.stable_version or None
        stage = "shadow"
        active: str | None = stable
        if cand:
            rollout = PersistedRolloutManager.load(
                ctx.workspace,
                ctx.model_family,
                candidate_sha=cand,
                stable_sha=stable,
            )
            if advance_rollout and all_passed:
                hb_report = (
                    holm_bonferroni_gate(ctx.offload_samples, fwer_alpha=ctx.fwer_alpha, min_n_eff=ctx.min_n_eff)
                    if ctx.offload_samples is not None
                    else HolmBonferroniReport(True, True, ctx.fwer_alpha, ctx.min_n_eff, (), ())
                )
                rollout.advance(hb_report)
            else:
                rollout.save()
            stage = rollout.manager.stage
            active = rollout.manager.active_sha
        return PromotionDecision(
            promoted=all_passed and stage == "promoted",
            stage=stage,
            model_family=ctx.model_family,
            candidate_version=ctx.candidate_version,
            active_version=active,
            receipts=receipts,
            blocking_reasons=blocking,
        )


def default_promotion_chain() -> PromotionGateChain:
    """Default 5-gate chain: Readiness -> Repro -> DomainGap -> Canary -> OffloadHolmBonferroni."""
    return PromotionGateChain(
        (
            ReadinessGate(),
            ReproGate(),
            DomainGapGate(),
            CanaryNonForgettingGate(),
            OffloadHolmBonferroniGate(),
        )
    )
