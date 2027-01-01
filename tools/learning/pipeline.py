"""Unified thin orchestrator dispatching through TrainerRegistry and PromotionGateChain."""

from __future__ import annotations

import json
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from adapters.wire import require
from ops.scratch import Scratch

from . import isolate, repro
from .amendments import (
    FileJournal,
    catalog_to_versions,
    load_amendment_bundle,
    load_workspace_state,
    save_workspace_state,
    versions_to_catalog,
)
from .evaluate import cmd_evaluate, evaluate_predictions
from .experiments import run_experiment
from .gates import PromotionContext, PromotionGateChain, default_promotion_chain
from .gold_dataset import (
    evaluate_gold_training_readiness,
    load_approved_gold_for_eval,
    load_approved_gold_for_training,
)
from .registry import Registry, Version
from .trainers.protocol import ModelFamilyPlugin
from .trainers.registry import TrainerRegistry, default_trainer_registry
from .unlearning import ExactUnlearningExecutor

__all__ = [
    "cmd_cycle",
    "cmd_evaluate",
    "cmd_export",
    "cmd_revoke_and_rollback",
    "cmd_train",
    "evaluate_gold_training_readiness",
    "evaluate_predictions",
    "load_approved_gold_for_eval",
    "load_approved_gold_for_training",
    "run_experiment",
]


def _build_registry(
    workspace: Path,
    authority: Any,
    state: Mapping[str, Any],
) -> tuple[Registry, dict[str, Version]]:
    models_root = workspace / "models"
    datasets = {digest: Path(p) for digest, p in (state.get("datasets") or {}).items()}
    catalog = catalog_to_versions(state.get("catalog") or {})
    return Registry(models_root, authority, datasets, state_path=workspace / "state.json"), catalog


def _register_base_model(reg: Registry, plugin: ModelFamilyPlugin, base_file: Path) -> Version:
    spec = plugin.spec
    return reg.register(
        spec.engine,
        spec.task,
        plugin.collect_base_files(base_file),
        spec.to_registry_contract(),
        f"base-{spec.engine}-{spec.task}-v0",
        spec.default_license,
        base_file.name,
    )


def _read_optional_metrics(out_dir: Path) -> dict[str, Any] | None:
    for name in ("train_metrics.json", "metrics.json", "provenance.json", "summary.json"):
        candidate = out_dir / name
        if candidate.is_file():
            return json.loads(candidate.read_text(encoding="utf-8"))
    return None


def _resolve_base_version(
    reg: Registry,
    catalog: dict[str, Version],
    plugin: ModelFamilyPlugin,
    *,
    base_version_key: str | None,
    base_file: Path | None,
) -> Version | None:
    if base_version_key is not None:
        require(base_version_key in catalog, "unknown base version")
        base_ver = catalog[base_version_key]
        reg.resolve(base_ver)
        return base_ver
    if base_file is not None:
        if not base_file.is_file():
            raise ValueError("missing base model file")
        base_ver = _register_base_model(reg, plugin, base_file)
        catalog[f"{plugin.spec.family_id}-base"] = base_ver
        return base_ver
    if plugin.spec.family_id in ("critic_v2", "l1_lora"):
        raise ValueError("missing base model file")
    return None


def _run_plugin_training(
    plugin: ModelFamilyPlugin,
    ds_dir: Path,
    *,
    auth: Any,
    base_dir: Path | None,
    isolated: bool,
    env_dir: Path | None,
    tess_dir: Path | None,
    allow_system_python: bool,
    hyperparams: Mapping[str, Any] | None,
) -> tuple[dict[str, bytes], dict[str, Any] | None, dict[str, Any]]:
    spec = plugin.spec
    with Scratch() as tmp:
        out_dir = Path(tmp) / "train_out"
        if isolated:
            train_kw: dict[str, Any] = {"authority": auth, "env_dir": env_dir, "tess_dir": tess_dir}
            if allow_system_python:
                train_kw["allow_system_python"] = True
            if spec.family_id not in isolate.PROCESSOR:
                train_kw["processor_override"] = spec.processor
            resources = isolate.train(spec.family_id, ds_dir, out_dir, base=base_dir, **train_kw)
        else:
            auth.open(ds_dir)
            plugin.train(ds_dir, out_dir, base_model_dir=base_dir, hyperparams=hyperparams)
            resources = {
                "contour": spec.contour,
                "wall_s": 0.0,
                "cpu_s": 0.0,
                "peak_kib": 0,
                "usd8": 0,
                "hardware_cost": None,
            }
        train_metrics = _read_optional_metrics(out_dir)
        model_files = plugin.validate_artifacts(out_dir, strict=False)
    return model_files, train_metrics, resources


def cmd_export(
    bundle_dir: Path,
    workspace: Path,
    *,
    purpose: str,
    processor: str,
    journal: FileJournal | None = None,
    clock: Any = None,
    trainer_registry: TrainerRegistry | None = None,
) -> dict[str, Any]:
    """Export eligible reviewed amendments into a SHA-256 dataset manifest."""
    bundle_dir = Path(bundle_dir).resolve()
    workspace = Path(workspace).resolve()
    treg = trainer_registry or default_trainer_registry()
    plugin = treg.get(processor)
    eff_processor = plugin.spec.processor if plugin is not None else processor
    kwargs: dict[str, Any] = {"journal": journal}
    if clock is not None:
        kwargs["clock"] = clock
    auth, _j, resolve_crop, _meta = load_amendment_bundle(bundle_dir, **kwargs)
    ds_dir, skipped = auth.export(workspace / "datasets", purpose, eff_processor, resolve_crop)
    manifest = auth.open(ds_dir)
    state = load_workspace_state(workspace)
    state["datasets"][ds_dir.name] = str(ds_dir)
    save_workspace_state(workspace, state)
    return {
        "action": "export",
        "dataset": ds_dir.name,
        "dataset_dir": str(ds_dir),
        "purpose": purpose,
        "processor": eff_processor,
        "cohorts": manifest["cohorts"],
        "row_count": len(manifest["rows"]),
        "skipped": dict(skipped),
    }


def cmd_train(
    bundle_dir: Path,
    workspace: Path,
    *,
    branch: str,
    dataset_sha: str,
    base_file: Path | None = None,
    base_version_key: str | None = None,
    purpose: str = "general",
    env_dir: Path | None = None,
    tess_dir: Path | None = None,
    allow_system_python: bool = False,
    isolated: bool = True,
    hyperparams: Mapping[str, Any] | None = None,
    trainer_spec_sha256: str | None = None,
    signing_key_pem: str | None = None,
    key_id: str | None = None,
    journal: FileJournal | None = None,
    clock: Any = None,
    trainer_registry: TrainerRegistry | None = None,
) -> dict[str, Any]:
    """Run plugin training on an admitted dataset and register the tuned version with provenance."""
    bundle_dir, workspace = Path(bundle_dir).resolve(), Path(workspace).resolve()
    plugin = (trainer_registry or default_trainer_registry()).require(branch)
    spec = plugin.spec
    kwargs: dict[str, Any] = {"journal": journal}
    if clock is not None:
        kwargs["clock"] = clock
    auth, _j, _resolve, _meta = load_amendment_bundle(bundle_dir, **kwargs)
    state = load_workspace_state(workspace)
    reg, catalog = _build_registry(workspace, auth, state)

    require(dataset_sha in reg.datasets, "unknown dataset")
    ds_dir = reg.datasets[dataset_sha]
    base_ver = _resolve_base_version(reg, catalog, plugin, base_version_key=base_version_key, base_file=base_file)
    model_files, train_metrics, resources = _run_plugin_training(
        plugin,
        ds_dir,
        auth=auth,
        base_dir=base_ver.path(reg.root) if base_ver is not None else None,
        isolated=isolated,
        env_dir=env_dir,
        tess_dir=tess_dir,
        allow_system_python=allow_system_python,
        hyperparams=hyperparams,
    )
    lineage = (
        f"lora-pp-ocrv6-{dataset_sha[:12]}"
        if spec.family_id == "l1_lora"
        else f"{spec.family_id}-contour-{spec.contour.lower()}-{dataset_sha[:12]}"
    )
    tuned_ver = reg.register(
        spec.engine,
        spec.task,
        model_files,
        spec.to_registry_contract(),
        lineage,
        spec.default_license,
        "reviewed-amendments",
        parents=(base_ver,) if base_ver is not None else (),
        run={"dataset": dataset_sha, "processor": spec.processor, "purpose": purpose},
        hyperparams=hyperparams,
        metrics_summary=train_metrics,
        trainer_spec_sha256=trainer_spec_sha256,
        signing_key_pem=signing_key_pem,
        key_id=key_id,
    )
    meta, _ = reg.resolve(tuned_ver)
    catalog[f"{spec.family_id}-tuned"] = tuned_ver
    state["catalog"] = versions_to_catalog(catalog, existing_raw=state.get("catalog"))
    save_workspace_state(workspace, state)
    return {
        "action": "train",
        "branch": spec.family_id,
        "dataset": dataset_sha,
        "base_version": base_ver.to_dict() if base_ver is not None else None,
        "tuned_version": tuned_ver.to_dict(),
        "admission": meta["admission"],
        "implementation_status": spec.implementation_status,
        "contract_stub": spec.contract_stub,
        "resources": resources,
        "train_metrics": train_metrics,
    }


def cmd_revoke_and_rollback(
    bundle_dir: Path,
    workspace: Path,
    *,
    grant: str,
    version_key: str,
    actor: str = "operator",
    journal: FileJournal | None = None,
    clock: Any = None,
) -> dict[str, Any]:
    """Execute Exact Unlearning by `family_id`, increment `catalog_epoch`, and roll back to `v0`."""
    bundle_dir, workspace = Path(bundle_dir).resolve(), Path(workspace).resolve()
    kwargs: dict[str, Any] = {"journal": journal}
    if clock is not None:
        kwargs["clock"] = clock
    auth, jrn, _resolve, meta = load_amendment_bundle(bundle_dir, **kwargs)
    state = load_workspace_state(workspace)
    reg, catalog = _build_registry(workspace, auth, state)
    require(version_key in catalog, "unknown version")
    target = catalog[version_key]

    executor = ExactUnlearningExecutor(registry=reg, journal=jrn, originals_dir=Path(meta["originals_dir"]))
    report = executor.execute_revocation(
        grant_or_family=grant, catalog=catalog, catalog_epoch=int(state.get("catalog_epoch", 1)), actor=actor
    )
    resolve_blocked = False
    try:
        reg.resolve(target)
    except ValueError:
        resolve_blocked = True
    rollback_ver = reg.rollback(target, catalog)
    persisted = load_workspace_state(workspace)
    persisted["catalog_epoch"] = report.catalog_epoch
    save_workspace_state(workspace, persisted)
    return {
        "action": "revoke",
        "grant": grant,
        "target_version": target.to_dict(),
        "impacted": list(report.disabled_versions),
        "disabled": list(report.disabled_versions),
        "revoked_families": list(report.revoked_families),
        "catalog_epoch": report.catalog_epoch,
        "resolve_blocked": resolve_blocked,
        "rollback_version": rollback_ver.to_dict(),
        "unlearning": report.to_dict(),
    }


def cmd_cycle(
    bundle_dir: Path,
    workspace: Path,
    *,
    branch: str,
    purpose: str = "general",
    base_file: Path | None = None,
    threshold: float = 0.85,
    verify_rollback: bool = False,
    env_dir: Path | None = None,
    tess_dir: Path | None = None,
    allow_system_python: bool = False,
    isolated: bool = True,
    advance_rollout: bool = False,
    clock: Any = None,
    trainer_registry: TrainerRegistry | None = None,
    gate_chain: PromotionGateChain | None = None,
) -> dict[str, Any]:
    """Run repro -> export -> train -> evaluate -> PromotionGateChain -> optional rollback."""
    bundle_dir, workspace = Path(bundle_dir).resolve(), Path(workspace).resolve()
    treg = trainer_registry or default_trainer_registry()
    plugin = treg.require(branch)
    env_rep = repro.verify_reproducibility(env_dir=env_dir, require_python_pins=(env_dir is not None))
    require(env_rep["ok"], "environment reproducibility check failed")

    bundle_journal = Path(bundle_dir) / "journal.jsonl"
    work_journal = FileJournal(workspace / "journal.jsonl")
    if bundle_journal.is_file() and not work_journal.path.exists():
        shutil.copy2(bundle_journal, work_journal.path)

    exp_rep = cmd_export(
        bundle_dir,
        workspace,
        purpose=purpose,
        processor=plugin.spec.processor,
        journal=work_journal,
        clock=clock,
        trainer_registry=treg,
    )
    train_rep = cmd_train(
        bundle_dir,
        workspace,
        branch=plugin.spec.family_id,
        dataset_sha=exp_rep["dataset"],
        base_file=base_file,
        purpose=purpose,
        env_dir=env_dir,
        tess_dir=tess_dir,
        allow_system_python=allow_system_python,
        isolated=isolated,
        journal=work_journal,
        clock=clock,
        trainer_registry=treg,
    )
    eval_rep = cmd_evaluate(
        bundle_dir,
        workspace,
        branch=plugin.spec.family_id,
        threshold=threshold,
        env_dir=env_dir,
        tess_dir=tess_dir,
        allow_system_python=allow_system_python,
        journal=work_journal,
        clock=clock,
        trainer_registry=treg,
    )
    promo = (gate_chain or default_promotion_chain()).evaluate(
        PromotionContext(
            model_family=plugin.spec.family_id,
            workspace=workspace,
            candidate_version=train_rep["tuned_version"]["version"],
            stable_version=train_rep["base_version"]["version"] if train_rep["base_version"] is not None else None,
            env_dir=env_dir,
            require_python_pins=(env_dir is not None),
            repro_report=env_rep,
            offload_summary=eval_rep.get("offloading"),
        ),
        advance_rollout=advance_rollout,
    )
    rollback_rep = None
    if verify_rollback:
        auth_kwargs: dict[str, Any] = {"journal": work_journal}
        if clock is not None:
            auth_kwargs["clock"] = clock
        auth, _j, _r, _m = load_amendment_bundle(bundle_dir, **auth_kwargs)
        grant_key = auth.open(Path(exp_rep["dataset_dir"]))["rows"][0]["grant"]
        rollback_rep = cmd_revoke_and_rollback(
            bundle_dir,
            workspace,
            grant=grant_key,
            version_key=f"{plugin.spec.family_id}-tuned",
            journal=work_journal,
            clock=clock,
        )
    return {
        "action": "cycle",
        "branch": plugin.spec.family_id,
        "reproducibility": env_rep,
        "export": exp_rep,
        "train": train_rep,
        "evaluate": eval_rep,
        "promotion": promo.to_dict(),
        "rollback": rollback_rep,
    }
