"""Declarative `TrainingSpec v1` experiment runner dispatching via TrainerRegistry + PromotionGateChain."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ops.scratch import Scratch

from . import isolate
from .amendments import FileJournal
from .cohort_guard import classify_dataset_admission
from .contracts import TrainingSpec
from .evaluate import cmd_evaluate
from .gates import PromotionContext, PromotionGateChain, default_promotion_chain, stage_candidate
from .io_utils import sha256_bytes
from .registry import Registry
from .trainers.protocol import ModelFamilyPlugin
from .trainers.registry import TrainerRegistry, default_trainer_registry

__all__ = ["run_experiment"]


def _read_optional_metrics(out_dir: Path) -> dict[str, Any] | None:
    for name in ("train_metrics.json", "metrics.json", "provenance.json", "summary.json"):
        candidate = out_dir / name
        if candidate.is_file():
            return json.loads(candidate.read_text(encoding="utf-8"))
    return None


def _execute_direct_train(
    spec: TrainingSpec,
    ds_dir: Path,
    plugin: ModelFamilyPlugin,
) -> tuple[dict[str, bytes], dict[str, Any], str, dict[str, Any]]:
    with Scratch() as tmp:
        out_dir = Path(tmp) / "train_out"
        base_model_dir = Path(spec.base_file).parent if spec.base_file else None
        if spec.isolated:
            env_p = Path(spec.env_dir) if spec.env_dir else None
            res = isolate.isolated(
                "train.py",
                plugin.spec.family_id,
                out_dir,
                [(ds_dir, "/data")],
                timeout=spec.timeout_s,
                env_dir=env_p,
                allow_system_python=spec.allow_system_python,
            )
            files = plugin.validate_artifacts(out_dir, strict=True)
            train_metrics = _read_optional_metrics(out_dir) or {}
            primary_sha = sha256_bytes(files[plugin.spec.required_artifacts[0]])
        else:
            tm = plugin.train(
                ds_dir, out_dir, base_model_dir=base_model_dir, hyperparams=spec.hyperparams, seed=spec.seed
            )
            files = plugin.validate_artifacts(out_dir, strict=True)
            train_metrics = tm.to_dict()
            primary_sha = tm.primary_sha256
            res = {"contour": plugin.spec.contour, "isolated": False}
    return files, train_metrics, primary_sha, res


def _run_direct_dataset_experiment(
    spec: TrainingSpec,
    workspace: Path,
    plugin: ModelFamilyPlugin,
    gate_chain: PromotionGateChain,
) -> dict[str, Any]:
    if spec.dataset.dataset_dir is None:
        raise ValueError("spec.dataset.dataset_dir is required")
    ds_dir = Path(spec.dataset.dataset_dir).resolve()
    manifest_path = ds_dir / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"missing_dataset_manifest:{manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    # TSR trains on samples.json. Only its trainer sees the rows actually consumed.
    tsr = plugin.spec.family_id == "tsr_edges"
    if tsr and "rows" in manifest:
        raise ValueError("tsr_manifest_rows")
    admission = None if tsr else classify_dataset_admission(manifest)
    signing_pem = Path(spec.signing_key_path).read_text(encoding="utf-8") if spec.signing_key_path else None

    files, train_metrics, primary_sha, res = _execute_direct_train(spec, ds_dir, plugin)
    if tsr:
        admission = json.loads(files["tsr_edge_model.json"])["admission"]
        if not isinstance(admission, str):
            raise ValueError("tsr_admission")
    reg = Registry(workspace / "models", None, {}, state_path=workspace / "state.json")
    tuned_ver = reg.register(
        plugin.spec.engine,
        plugin.spec.task,
        files,
        plugin.spec.to_registry_contract(),
        f"{plugin.spec.family_id}-{spec.experiment_id}",
        plugin.spec.default_license,
        str(ds_dir.name),
        admission=admission,
        hyperparams=spec.hyperparams,
        metrics_summary=train_metrics,
        trainer_spec_sha256=spec.sha256(),
        signing_key_pem=signing_pem,
        key_id=spec.key_id,
    )
    stage_candidate(workspace, plugin.spec.family_id, tuned_ver)
    promo = gate_chain.evaluate(
        PromotionContext(
            model_family=plugin.spec.family_id,
            workspace=workspace,
            candidate_version=tuned_ver.version,
            stable_version=None,
            spec=spec,
            env_dir=Path(spec.env_dir) if spec.env_dir else None,
            require_python_pins=(spec.env_dir is not None),
            gate_flags=spec.gates,
            offload_summary={
                "admitted": False,
                "mode": "direct_dataset_unevaluated",
                "reason": "unevaluated_direct_dataset",
            },
        ),
        advance_rollout=False,
    )
    return {
        "action": "run-spec",
        "experiment_id": spec.experiment_id,
        "spec_sha256": spec.sha256(),
        "model_family": plugin.spec.family_id,
        "admission": admission,
        "tuned_version": tuned_ver.to_dict(),
        "primary_sha256": primary_sha,
        "resources": res,
        "train_metrics": train_metrics,
        "promotion": promo.to_dict(),
    }


def run_experiment(
    spec: TrainingSpec,
    workspace: Path,
    *,
    trainer_registry: TrainerRegistry | None = None,
    gate_chain: PromotionGateChain | None = None,
    journal: FileJournal | None = None,
    clock: Any = None,
) -> dict[str, Any]:
    """Execute a validated `TrainingSpec` end-to-end through `TrainerRegistry` and `PromotionGateChain`."""
    from .pipeline import cmd_export, cmd_train

    workspace = Path(workspace).resolve()
    treg = trainer_registry or default_trainer_registry()
    plugin = treg.require(spec.model_family)
    chain = gate_chain or default_promotion_chain()

    if spec.dataset.bundle_dir is None:
        return _run_direct_dataset_experiment(spec, workspace, plugin, chain)

    bundle_dir = Path(spec.dataset.bundle_dir).resolve()
    env_p = Path(spec.env_dir) if spec.env_dir else None
    tess_p = Path(spec.tess_dir) if spec.tess_dir else None
    signing_pem = Path(spec.signing_key_path).read_text(encoding="utf-8") if spec.signing_key_path else None

    ds_sha = spec.dataset.dataset_sha
    export_rep: dict[str, Any] | None = None
    if ds_sha is None:
        export_rep = cmd_export(
            bundle_dir,
            workspace,
            purpose=spec.purpose,
            processor=plugin.spec.processor,
            journal=journal,
            clock=clock,
            trainer_registry=treg,
        )
        ds_sha = str(export_rep["dataset"])

    train_rep = cmd_train(
        bundle_dir,
        workspace,
        branch=plugin.spec.family_id,
        dataset_sha=ds_sha,
        base_file=Path(spec.base_file) if spec.base_file else None,
        base_version_key=spec.base_version_key,
        purpose=spec.purpose,
        env_dir=env_p,
        tess_dir=tess_p,
        allow_system_python=spec.allow_system_python,
        isolated=spec.isolated,
        hyperparams=spec.hyperparams,
        trainer_spec_sha256=spec.sha256(),
        signing_key_pem=signing_pem,
        key_id=spec.key_id,
        journal=journal,
        clock=clock,
        trainer_registry=treg,
    )
    eval_rep: dict[str, Any] | None = None
    bundle_meta = json.loads((bundle_dir / "bundle.json").read_text(encoding="utf-8"))
    if bundle_meta.get("validation") and train_rep["base_version"] is not None:
        eval_rep = cmd_evaluate(
            bundle_dir,
            workspace,
            branch=plugin.spec.family_id,
            threshold=float(spec.gates.get("threshold", 0.85)),
            env_dir=env_p,
            tess_dir=tess_p,
            allow_system_python=spec.allow_system_python,
            journal=journal,
            clock=clock,
            trainer_registry=treg,
        )
    promo = chain.evaluate(
        PromotionContext(
            model_family=plugin.spec.family_id,
            workspace=workspace,
            candidate_version=train_rep["tuned_version"]["version"],
            stable_version=None,
            spec=spec,
            env_dir=env_p,
            require_python_pins=(env_p is not None),
            gate_flags=spec.gates,
            offload_summary=eval_rep.get("offloading") if eval_rep else None,
            fwer_alpha=float(spec.gates.get("fwer_alpha", 0.05)),
            min_n_eff=float(spec.gates.get("min_n_eff", 200.0)),
        ),
        advance_rollout=bool(spec.gates.get("advance_rollout", False)),
    )
    return {
        "action": "run-spec",
        "experiment_id": spec.experiment_id,
        "spec_sha256": spec.sha256(),
        "model_family": plugin.spec.family_id,
        "export": export_rep,
        "train": train_rep,
        "evaluate": eval_rep,
        "promotion": promo.to_dict(),
    }
