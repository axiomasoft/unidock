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
from tools.learning.registry import Version, workspace_writer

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
    "stage_candidate",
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
        ok = rep.get("ok") is True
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
        if ctx.offload_summary is not None and ctx.offload_summary.get("admitted") is not True:
            reason = str(ctx.offload_summary.get("reason") or "").strip() or "offloading_not_admitted"
            return GateReceipt(self.name, False, True, (reason,), dict(ctx.offload_summary))
        if ctx.offload_samples is not None:
            rep = holm_bonferroni_gate(
                ctx.offload_samples,
                fwer_alpha=ctx.fwer_alpha,
                min_n_eff=ctx.min_n_eff,
            )
            return GateReceipt(self.name, rep.admitted, True, rep.blocking_reasons, rep.to_dict())
        if ctx.offload_summary is not None:
            return GateReceipt(self.name, True, True, (), dict(ctx.offload_summary))
        if required:
            return GateReceipt(self.name, False, True, ("missing_offload_evaluation",))
        return GateReceipt(self.name, True, False, (), {"skipped": True})


def _restore(raw: Any) -> OffloadRolloutManager | None:
    """Reject inconsistent records, including legacy shadow candidates used as their own baseline."""
    if not isinstance(raw, Mapping):
        return None
    candidate, stable, stage = raw.get("candidate_sha"), raw.get("stable_sha"), raw.get("stage")
    if not isinstance(candidate, str) or not candidate or stable == candidate:
        return None
    if stable is not None and (not isinstance(stable, str) or not stable):
        return None
    if stage not in ("shadow", "canary_5", "canary_20", "promoted", "rolled_back"):
        return None
    expected = candidate if stage == "promoted" else stable
    if "active_sha" not in raw or raw["active_sha"] != expected:
        return None
    mgr = OffloadRolloutManager(candidate_sha=candidate, stable_sha=stable)
    mgr.stage = stage
    mgr.active_sha = expected
    return mgr


def _entry(mgr: OffloadRolloutManager) -> dict[str, Any]:
    return {
        "candidate_sha": mgr.candidate_sha,
        "stable_sha": mgr.stable_sha,
        "stage": mgr.stage,
        "canary_percent": mgr.canary_percent(),
        "active_sha": mgr.active_sha,
    }


def _save(workspace: Path | str, state: dict[str, Any]) -> None:
    state["catalog_epoch"] += 1
    save_workspace_state(workspace, state)


def stage_candidate(workspace: Path, family: str, candidate: Version, *, base: Version | None = None) -> None:
    """Publish a catalog entry and its inactive rollout in the same atomic replacement."""
    with workspace_writer(workspace):
        state = load_workspace_state(workspace)
        catalog = state["catalog"]
        prior = _restore(state["rollouts"].get(family))
        active = prior.active_sha if prior else None
        if prior and prior.candidate_sha == candidate.version:
            active = prior.stable_sha
        previous = next(
            (
                entry
                for entry in catalog.values()
                if active
                and entry.get("version") == active
                and (entry.get("engine"), entry.get("task")) == (candidate.engine, candidate.task)
            ),
            None,
        )
        if previous is not None:
            catalog[f"{family}-stable"] = previous
        if base is not None:
            catalog[f"{family}-base"] = base.to_dict()
        catalog[f"{family}-tuned"] = candidate.to_dict()
        staged = OffloadRolloutManager(candidate_sha=candidate.version, stable_sha=active if previous else None)
        if (
            prior
            and prior.candidate_sha == candidate.version
            and prior.stable_sha == staged.stable_sha
            and prior.stage != "promoted"
        ):
            staged = prior
        state["rollouts"][family] = _entry(staged)
        _save(workspace, state)


class PersistedRolloutManager:
    """Persist rollout transitions only for the candidate that was evaluated."""

    def __init__(
        self, workspace: Path | str, model_family: str, manager: OffloadRolloutManager, previous: Any = None
    ) -> None:
        self.workspace = Path(workspace)
        self.model_family = model_family
        self.manager = manager
        self._previous = previous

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
        raw = state["rollouts"].get(model_family)
        staged = state["catalog"].get(f"{model_family}-tuned")
        if staged is not None and staged.get("version") != candidate_sha:
            raise ValueError("stale_rollout_candidate")
        prior = _restore(raw)
        if prior and prior.candidate_sha == candidate_sha:
            mgr = prior
        else:
            if isinstance(raw, Mapping) and stable_sha == raw.get("candidate_sha"):
                stable_sha = prior.active_sha if prior and prior.stage == "promoted" else None
            mgr = OffloadRolloutManager(candidate_sha=candidate_sha, stable_sha=stable_sha)
        return cls(workspace, model_family, mgr, raw)

    def save(self) -> dict[str, Any]:
        with workspace_writer(self.workspace):
            state = load_workspace_state(self.workspace)
            if state["rollouts"].get(self.model_family) != self._previous:
                raise ValueError("stale_rollout_state")
            entry = _entry(self.manager)
            if entry != self._previous:
                state["rollouts"][self.model_family] = entry
                _save(self.workspace, state)
                self._previous = entry.copy()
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
        report = None
        if advance_rollout and not blocking:
            # Aggregates diagnose cascade quality but do not establish class-level non-regression.
            if ctx.offload_samples is None:
                reason = "missing_offload_evaluation" if ctx.offload_summary is None else "missing_protected_classes"
                blocking = (reason,)
            else:
                report = holm_bonferroni_gate(ctx.offload_samples, fwer_alpha=ctx.fwer_alpha, min_n_eff=ctx.min_n_eff)
                blocking = report.blocking_reasons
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
            if report is not None and all_passed:
                rollout.advance(report)
            elif blocking and rollout.manager.stage in ("canary_5", "canary_20", "promoted"):
                rollout.verify_or_rollback(cand, regression_detected=True)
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
