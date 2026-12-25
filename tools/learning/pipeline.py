"""Unified CLI pipeline for isolated Gradual Offloading training, evaluation, and rollback."""

from __future__ import annotations

from collections.abc import Mapping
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
from .registry import Registry, Version

__all__ = [
    "cmd_cycle",
    "cmd_evaluate",
    "cmd_export",
    "cmd_revoke_and_rollback",
    "cmd_train",
    "evaluate_predictions",
]


def _contract_for_branch(branch: str) -> dict[str, Any]:
    if branch == "comma":
        return {
            "operation": "comma",
            "input": "RGB8",
            "schema": 1,
            "output": "probability",
            "memory_mib": 64,
            "cpu_ms": 200,
            "usd8": 0,
            "gpu": False,
        }
    if branch == "numbers":
        return {
            "operation": "read",
            "input": "RGB8",
            "schema": 1,
            "output": "lexeme",
            "memory_mib": 128,
            "cpu_ms": 500,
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
    return Registry(models_root, authority, datasets), catalog


def cmd_export(
    bundle_dir: Path,
    workspace: Path,
    *,
    purpose: str,
    processor: str,
    journal: FileJournal | None = None,
    clock: Any = None,
) -> dict[str, Any]:
    """Exports eligible reviewed amendments into a SHA-256 dataset manifest."""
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


def _register_comma_base(reg: Registry, base_file: Path | None) -> Version:
    if base_file is not None:
        files = {"reader.tflite": base_file.read_bytes()}
        source = str(base_file.name)
    else:
        raise ValueError("base_file or base_version required for comma branch")
    return reg.register(
        "litert",
        "comma",
        files,
        _contract_for_branch("comma"),
        "base-comma-v1",
        "Apache-2.0",
        source,
    )


def _register_numbers_base(reg: Registry, base_file: Path) -> Version:
    return reg.register(
        "tesseract",
        "read",
        {"reader.traineddata": base_file.read_bytes()},
        _contract_for_branch("numbers"),
        "base-rus-traineddata",
        "Apache-2.0",
        base_file.name,
    )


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
    tesstrain_dir: Path | None = None,
    journal: FileJournal | None = None,
    clock: Any = None,
) -> dict[str, Any]:
    """Runs isolated bwrap training on an admitted dataset and registers the tuned version."""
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
        _bmeta, base_files = reg.resolve(base_ver)
        resolved_base_file = base_files.get("reader.traineddata") if branch == "numbers" else None
    elif branch == "numbers":
        require(base_file is not None and base_file.is_file(), "missing base traineddata")
        base_ver = _register_numbers_base(reg, base_file)
        catalog[f"{branch}-base"] = base_ver
        resolved_base_file = base_file
    else:
        require(base_file is not None and base_file.is_file(), "missing base litert model")
        base_ver = _register_comma_base(reg, base_file)
        catalog[f"{branch}-base"] = base_ver
        resolved_base_file = base_file

    with Scratch() as tmp:
        out_dir = Path(tmp) / "train_out"
        resources = isolate.train(
            branch,
            ds_dir,
            out_dir,
            base=resolved_base_file,
            authority=auth,
            env_dir=env_dir,
            tess_dir=tess_dir,
            tesstrain_dir=tesstrain_dir,
        )
        if branch == "comma":
            model_files = {
                "reader.tflite": (out_dir / "comma.tflite").read_bytes(),
                "reader.keras": (out_dir / "inference.keras").read_bytes(),
                "fingerprints.json": (out_dir / "fingerprints.json").read_bytes(),
            }
            engine, task = "litert", "comma"
        else:
            model_files = {
                "reader.traineddata": (out_dir / "numbers.traineddata").read_bytes(),
                "integer.traineddata": (out_dir / "integer.traineddata").read_bytes(),
            }
            engine, task = "tesseract", "read"

    tuned_ver = reg.register(
        engine,
        task,
        model_files,
        _contract_for_branch(branch),
        f"tuned-{branch}-{dataset_sha[:12]}",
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
    """Appends revocation to journal, disables impacted versions, and verifies safe parent rollback."""
    kwargs: dict[str, Any] = {"journal": journal}
    if clock is not None:
        kwargs["clock"] = clock
    auth, jrn, _resolve, _meta = load_amendment_bundle(bundle_dir, **kwargs)
    state = load_workspace_state(workspace)
    reg, catalog = _build_registry(workspace, auth, state)
    require(version_key in catalog, "unknown version")
    target = catalog[version_key]

    jrn.revoke(grant, actor=actor, grant_id=grant)
    impacted = reg.impacted(grant, catalog)
    disabled = reg.disable(grant, catalog)
    resolve_blocked = False
    try:
        reg.resolve(target)
    except ValueError:
        resolve_blocked = True
    rollback_ver = reg.rollback(target, catalog)
    return {
        "action": "revoke",
        "grant": grant,
        "target_version": vars(target),
        "impacted": impacted,
        "disabled": disabled,
        "resolve_blocked": resolve_blocked,
        "rollback_version": vars(rollback_ver),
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
    tesstrain_dir: Path | None = None,
    clock: Any = None,
) -> dict[str, Any]:
    """Runs check-env -> export -> train -> evaluate -> optional revocation rollback drill."""
    env_rep = repro.verify_reproducibility(
        env_dir=env_dir,
        tess_root=Path(tess_dir).parents[1] if tess_dir is not None else None,
        box_script=(Path(tesstrain_dir) / "generate_line_box.py") if tesstrain_dir is not None else None,
        require_tesstrain=(branch == "numbers"),
    )
    require(env_rep["ok"], "environment reproducibility check failed")

    # Use a dedicated workspace journal copy when verifying rollback so caller bundle stays intact.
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
        tesstrain_dir=tesstrain_dir,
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
