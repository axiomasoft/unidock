"""Unified CLI pipeline for 2-contour training, evaluation, and Exact Unlearning rollback."""

from __future__ import annotations

from collections.abc import Mapping
import json
from pathlib import Path
import shutil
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
from .gold_dataset import (
    evaluate_gold_training_readiness,
    load_approved_gold_for_eval,
    load_approved_gold_for_training,
)
from .registry import Registry, Version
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
]


def _contract_for_branch(branch: str) -> dict[str, Any]:
    if branch == "critic_v2":
        return {
            "operation": "critic_v2",
            "input": "RGB8",
            "schema": 1,
            "output": "critic_v2",
            "memory_mib": 128,
            "cpu_ms": 5,
            "usd8": 0,
            "gpu": False,
        }
    if branch == "l1_lora":
        return {
            "operation": "read",
            "input": "RGB8",
            "schema": 1,
            "output": "lexeme",
            "memory_mib": 512,
            "cpu_ms": 2500,
            "usd8": 0,
            "gpu": False,
        }
    raise ValueError(f"unsupported branch: {branch}")


def _build_registry(
    workspace: Path,
    authority: Any,
    state: Mapping[str, Any],
) -> tuple[Registry, dict[str, Version]]:
    models_root = workspace / "models"
    datasets = {digest: Path(p) for digest, p in (state.get("datasets") or {}).items()}
    catalog = catalog_to_versions(state.get("catalog") or {})
    return Registry(models_root, authority, datasets, state_path=workspace / "state.json"), catalog


def cmd_export(
    bundle_dir: Path,
    workspace: Path,
    *,
    purpose: str,
    processor: str,
    journal: FileJournal | None = None,
    clock: Any = None,
) -> dict[str, Any]:
    """Export eligible reviewed amendments into a SHA-256 dataset manifest."""
    bundle_dir = Path(bundle_dir).resolve()
    workspace = Path(workspace).resolve()
    kwargs: dict[str, Any] = {"journal": journal}
    if clock is not None:
        kwargs["clock"] = clock
    auth, _j, resolve_crop, _meta = load_amendment_bundle(bundle_dir, **kwargs)
    ds_dir, skipped = auth.export(workspace / "datasets", purpose, processor, resolve_crop)
    manifest = auth.open(ds_dir)
    state = load_workspace_state(workspace)
    state["datasets"][ds_dir.name] = str(ds_dir)
    save_workspace_state(workspace, state)
    return {
        "action": "export",
        "dataset": ds_dir.name,
        "dataset_dir": str(ds_dir),
        "purpose": purpose,
        "processor": processor,
        "cohorts": manifest["cohorts"],
        "row_count": len(manifest["rows"]),
        "skipped": dict(skipped),
    }


def _register_base_model(reg: Registry, branch: str, base_file: Path) -> Version:
    if branch == "critic_v2":
        return reg.register(
            "multitask-critic",
            "critic_v2",
            {"critic_v2.weights.bin": base_file.read_bytes()},
            _contract_for_branch("critic_v2"),
            "base-critic-v2-v0",
            "Apache-2.0",
            base_file.name,
        )
    if branch == "l1_lora":
        return reg.register(
            "pp-ocrv6",
            "read",
            {"pp_ocrv6_rec_cyrillic.onnx": base_file.read_bytes()},
            _contract_for_branch("l1_lora"),
            "base-pp-ocrv6-v0",
            "Apache-2.0",
            base_file.name,
        )
    raise ValueError(f"unsupported branch: {branch}")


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
    journal: FileJournal | None = None,
    clock: Any = None,
) -> dict[str, Any]:
    """Run isolated Contour A/B training on an admitted dataset and register tuned version."""
    bundle_dir = Path(bundle_dir).resolve()
    workspace = Path(workspace).resolve()
    require(branch in isolate.PROCESSOR, "branch")
    kwargs: dict[str, Any] = {"journal": journal}
    if clock is not None:
        kwargs["clock"] = clock
    auth, _j, _resolve, _meta = load_amendment_bundle(bundle_dir, **kwargs)
    state = load_workspace_state(workspace)
    reg, catalog = _build_registry(workspace, auth, state)

    require(dataset_sha in reg.datasets, "unknown dataset")
    ds_dir = reg.datasets[dataset_sha]

    if base_version_key is not None:
        require(base_version_key in catalog, "unknown base version")
        base_ver = catalog[base_version_key]
        reg.resolve(base_ver)
    else:
        if base_file is None or not base_file.is_file():
            raise ValueError("missing base model file")
        base_ver = _register_base_model(reg, branch, base_file)
        catalog[f"{branch}-base"] = base_ver

    with Scratch() as tmp:
        out_dir = Path(tmp) / "train_out"
        resources = isolate.train(
            branch,
            ds_dir,
            out_dir,
            base=base_ver.path(reg.root),
            authority=auth,
            env_dir=env_dir,
            tess_dir=tess_dir,
        )
        metrics_file = out_dir / "train_metrics.json"
        train_metrics = json.loads(metrics_file.read_text(encoding="utf-8")) if metrics_file.is_file() else None
        if branch == "critic_v2":
            model_files = {
                "critic_v2.weights.bin": (out_dir / "critic_v2.weights.bin").read_bytes(),
                "critic_v2.manifest.json": (out_dir / "critic_v2.manifest.json").read_bytes(),
                "fingerprints.json": (out_dir / "fingerprints.json").read_bytes(),
                "artifact.sha256": (out_dir / "artifact.sha256").read_bytes(),
            }
            engine, task = "multitask-critic", "critic_v2"
            lineage = f"critic-v2-contour-a-{dataset_sha[:12]}"
        else:
            model_files = {
                "lora_adapter.bin": (out_dir / "lora_adapter.bin").read_bytes(),
                "provenance.json": (out_dir / "provenance.json").read_bytes(),
                "fingerprints.json": (out_dir / "fingerprints.json").read_bytes(),
            }
            engine, task = "pp-ocrv6", "read"
            lineage = f"lora-pp-ocrv6-{dataset_sha[:12]}"

    tuned_ver = reg.register(
        engine,
        task,
        model_files,
        _contract_for_branch(branch),
        lineage,
        "Apache-2.0",
        "reviewed-amendments",
        parents=(base_ver,),
        run={"dataset": dataset_sha, "processor": isolate.PROCESSOR[branch], "purpose": purpose},
    )
    meta, _ = reg.resolve(tuned_ver)
    catalog[f"{branch}-tuned"] = tuned_ver
    state["catalog"] = versions_to_catalog(catalog)
    save_workspace_state(workspace, state)
    return {
        "action": "train",
        "branch": branch,
        "dataset": dataset_sha,
        "base_version": vars(base_ver),
        "tuned_version": vars(tuned_ver),
        "admission": meta["admission"],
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
    bundle_dir = Path(bundle_dir).resolve()
    workspace = Path(workspace).resolve()
    kwargs: dict[str, Any] = {"journal": journal}
    if clock is not None:
        kwargs["clock"] = clock
    auth, jrn, _resolve, meta = load_amendment_bundle(bundle_dir, **kwargs)
    state = load_workspace_state(workspace)
    reg, catalog = _build_registry(workspace, auth, state)
    require(version_key in catalog, "unknown version")
    target = catalog[version_key]

    executor = ExactUnlearningExecutor(
        registry=reg,
        journal=jrn,
        originals_dir=Path(meta["originals_dir"]),
    )
    report = executor.execute_revocation(
        grant_or_family=grant,
        catalog=catalog,
        catalog_epoch=int(state.get("catalog_epoch", 1)),
        actor=actor,
    )
    resolve_blocked = False
    try:
        reg.resolve(target)
    except ValueError:
        resolve_blocked = True
    rollback_ver = reg.rollback(target, catalog)
    # Reload state after Registry.disable()/rollback() persisted tombstones and bump catalog_epoch.
    persisted = load_workspace_state(workspace)
    persisted["catalog_epoch"] = report.catalog_epoch
    save_workspace_state(workspace, persisted)
    return {
        "action": "revoke",
        "grant": grant,
        "target_version": vars(target),
        "impacted": list(report.disabled_versions),
        "disabled": list(report.disabled_versions),
        "revoked_families": list(report.revoked_families),
        "catalog_epoch": report.catalog_epoch,
        "resolve_blocked": resolve_blocked,
        "rollback_version": vars(rollback_ver),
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
    clock: Any = None,
) -> dict[str, Any]:
    """Run check-env -> export -> train -> evaluate -> optional Exact Unlearning rollback drill."""
    bundle_dir = Path(bundle_dir).resolve()
    workspace = Path(workspace).resolve()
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
        processor=isolate.PROCESSOR[branch],
        journal=work_journal,
        clock=clock,
    )
    train_rep = cmd_train(
        bundle_dir,
        workspace,
        branch=branch,
        dataset_sha=exp_rep["dataset"],
        base_file=base_file,
        purpose=purpose,
        env_dir=env_dir,
        tess_dir=tess_dir,
        journal=work_journal,
        clock=clock,
    )
    eval_rep = cmd_evaluate(
        bundle_dir,
        workspace,
        branch=branch,
        threshold=threshold,
        env_dir=env_dir,
        tess_dir=tess_dir,
        journal=work_journal,
        clock=clock,
    )
    rollback_rep = None
    if verify_rollback:
        auth_kwargs: dict[str, Any] = {"journal": work_journal}
        if clock is not None:
            auth_kwargs["clock"] = clock
        auth, _j, _r, _m = load_amendment_bundle(bundle_dir, **auth_kwargs)
        manifest = auth.open(Path(exp_rep["dataset_dir"]))
        grant_key = manifest["rows"][0]["grant"]
        rollback_rep = cmd_revoke_and_rollback(
            bundle_dir,
            workspace,
            grant=grant_key,
            version_key=f"{branch}-tuned",
            journal=work_journal,
            clock=clock,
        )
    return {
        "action": "cycle",
        "branch": branch,
        "reproducibility": env_rep,
        "export": exp_rep,
        "train": train_rep,
        "evaluate": eval_rep,
        "rollback": rollback_rep,
    }
