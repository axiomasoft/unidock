"""CLI entrypoint: `python3 -B -m tools.learning <subcommand>`."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from pathlib import Path

from . import backup, dev_cohort, dev_cohort_intake, layout, pipeline, repro, synthetic_train, tsr_dataset
from .contracts import TrainingSpec
from .trainers.registry import default_trainer_registry


def _print_json(data: object) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True))


def _add_cohort_subcommands(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p_env = sub.add_parser("check-env", help="Verify learning manifests, python pins, and bwrap")
    p_env.add_argument("--env-dir", type=Path, default=None)
    p_env.add_argument("--no-python-pins", action="store_true")

    p_gold = sub.add_parser("check-gold", help="Check gold_verified Readiness Gate and cohort isolation")
    p_gold.add_argument("--validation-snapshots", type=Path, default=Path("corpus/snapshots"))
    p_gold.add_argument("--train-snapshots", type=Path, default=None)
    p_gold.add_argument("--synthetic-count", type=int, default=0)
    p_gold.add_argument("--synthetic-dir", type=Path, default=None)
    p_gold.add_argument("--allow-model-verified-silver", action="store_true")

    paths = layout.LearningPaths.from_root()
    p_init_lay = sub.add_parser("init-layout", help="Initialize dedicated learning/ workspace and layout.json")
    p_init_lay.add_argument("--root", type=Path, default=None)

    p_chk_lay = sub.add_parser("check-layout", help="Validate learning/layout.json and per-family dataset schemas")
    p_chk_lay.add_argument("--root", type=Path, default=None)

    p_syn = sub.add_parser("generate-synthetic", help="Generate deterministic 48x192 RGB synthetic crops outside Git")
    p_syn.add_argument("--out", type=Path, default=paths.synthetic_dir)
    p_syn.add_argument("--count", type=int, default=5000)
    p_syn.add_argument("--seed", type=int, default=20261224)

    p_init = sub.add_parser(
        "init-dev-cohort", help="Initialize isolated development cohort workspace disjoint from validation"
    )
    p_init.add_argument("--out", type=Path, default=paths.dev_cohort_dir)
    p_init.add_argument("--validation-snapshots", type=Path, default=Path("corpus/snapshots"))

    p_in = sub.add_parser(
        "intake-dev-cohort", help="Validate D15 non-overlap, register dev docs, and emit hard-case taxonomy report"
    )
    p_in.add_argument("--dev-cohort", type=Path, default=paths.dev_cohort_dir)
    p_in.add_argument("--validation-snapshots", type=Path, default=Path("corpus/snapshots"))
    p_in.add_argument("--synthetic-dir", type=Path, default=paths.synthetic_dir)
    p_in.add_argument("--register-file", type=Path, default=None)
    p_in.add_argument("--family-id", default=None)
    p_in.add_argument("--category", default=None)
    p_in.add_argument("--notes", default="")
    p_in.add_argument("--out", type=Path, default=None)
    p_in.add_argument("--md-out", type=Path, default=None)

    p_eb = sub.add_parser("export-dev-bundle", help="Export human-approved development cohort into a D15 bundle.json")
    p_eb.add_argument("--train-snapshots", type=Path, required=True)
    p_eb.add_argument("--unpacked-dir", type=Path, default=None)
    p_eb.add_argument("--synthetic-dir", type=Path, default=paths.synthetic_dir)
    p_eb.add_argument("--validation-snapshots", type=Path, default=Path("corpus/snapshots"))
    p_eb.add_argument("--out", type=Path, default=paths.dev_bundle_dir)
    p_eb.add_argument("--purpose", default="general")
    p_eb.add_argument("--processor", default="critic_v2")
    p_eb.add_argument("--allow-model-verified-silver", action="store_true")
    p_eb.add_argument("--full-verify", action="store_true")

    p_ts = sub.add_parser(
        "train-synthetic",
        help="Train tsr_edges and MultiTaskCellCriticV2 strictly on synthetic data in Contour A bwrap",
    )
    p_ts.add_argument("--synthetic-dir", type=Path, default=paths.synthetic_dir)
    p_ts.add_argument("--models-dir", type=Path, default=paths.models_dir)
    p_ts.add_argument("--validation-snapshots", type=Path, default=Path("corpus/snapshots"))
    p_ts.add_argument("--env-dir", type=Path, default=layout.resolve_env_dir())

    p_td = sub.add_parser(
        "build-tsr-dataset",
        help="Extract D15-isolated 14-feature TSR edge dataset from approved full-page table snapshots",
    )
    p_td.add_argument("--train-snapshots", type=Path, required=True)
    p_td.add_argument("--unpacked-dir", type=Path, required=True)
    p_td.add_argument("--out", type=Path, default=paths.dataset_dir("tsr_edges") / "dev-fullpage")
    p_td.add_argument("--validation-snapshots", type=Path, default=Path("corpus/snapshots"))
    p_td.add_argument("--allow-model-verified-silver", action="store_true")
    p_td.add_argument("--max-pages", type=int, default=None)
    p_td.add_argument("--seed", type=int, default=20261224)


def _add_training_subcommands(
    sub: argparse._SubParsersAction[argparse.ArgumentParser],
    branches: tuple[str, ...],
) -> None:
    sub.add_parser("list-models", help="List all model families registered in TrainerRegistry")

    p_spec = sub.add_parser("run-spec", help="Run a declarative TrainingSpec v1 JSON experiment")
    p_spec.add_argument("spec", type=Path)
    p_spec.add_argument("--workspace", type=Path, required=True)

    p_exp = sub.add_parser("export", help="Export eligible reviewed amendments to a SHA-256 dataset")
    p_exp.add_argument("--bundle", type=Path, required=True)
    p_exp.add_argument("--workspace", type=Path, required=True)
    p_exp.add_argument("--purpose", default="general")
    p_exp.add_argument("--processor", required=True)

    p_tr = sub.add_parser("train", help="Run isolated Contour A/B training and register tuned version")
    p_tr.add_argument("--bundle", type=Path, required=True)
    p_tr.add_argument("--workspace", type=Path, required=True)
    p_tr.add_argument("--branch", choices=branches, required=True)
    p_tr.add_argument("--dataset", required=True)
    p_tr.add_argument("--purpose", default="general")
    p_tr.add_argument("--base-file", type=Path, default=None)
    p_tr.add_argument("--base-version", default=None)
    p_tr.add_argument("--env-dir", type=Path, default=None)
    p_tr.add_argument("--tess-dir", type=Path, default=None)
    p_tr.add_argument("--allow-system-python", action="store_true")

    p_ev = sub.add_parser("evaluate", help="Evaluate base vs tuned inside bwrap and measure offloading")
    p_ev.add_argument("--bundle", type=Path, required=True)
    p_ev.add_argument("--workspace", type=Path, required=True)
    p_ev.add_argument("--branch", choices=branches, required=True)
    p_ev.add_argument("--base-version", default=None)
    p_ev.add_argument("--tuned-version", default=None)
    p_ev.add_argument("--threshold", type=float, default=0.85)
    p_ev.add_argument("--env-dir", type=Path, default=None)
    p_ev.add_argument("--tess-dir", type=Path, default=None)
    p_ev.add_argument("--allow-system-python", action="store_true")

    p_rv = sub.add_parser("revoke", help="Exact Unlearning by family_id, catalog_epoch++, and rollback")
    p_rv.add_argument("--bundle", type=Path, required=True)
    p_rv.add_argument("--workspace", type=Path, required=True)
    p_rv.add_argument("--grant", required=True)
    p_rv.add_argument("--version", required=True)
    p_rv.add_argument("--actor", default="operator")

    p_cy = sub.add_parser(
        "cycle", help="Run check-env -> export -> train -> evaluate -> PromotionGates -> optional rollback"
    )
    p_cy.add_argument("--bundle", type=Path, required=True)
    p_cy.add_argument("--workspace", type=Path, required=True)
    p_cy.add_argument("--branch", choices=branches, required=True)
    p_cy.add_argument("--purpose", default="general")
    p_cy.add_argument("--base-file", type=Path, default=None)
    p_cy.add_argument("--threshold", type=float, default=0.85)
    p_cy.add_argument("--verify-rollback", action="store_true")
    p_cy.add_argument("--env-dir", type=Path, default=None)
    p_cy.add_argument("--tess-dir", type=Path, default=None)
    p_cy.add_argument("--allow-system-python", action="store_true")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tools.learning", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    branches = default_trainer_registry().list_ids()
    _add_cohort_subcommands(sub)
    _add_training_subcommands(sub, branches)
    _add_backup_subcommand(sub)
    return parser


def _add_backup_subcommand(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p_bak = sub.add_parser("backup", help="Create, inspect, or restore portable learning backups")
    bak_sub = p_bak.add_subparsers(dest="backup_command", required=True)

    p_create = bak_sub.add_parser("create", help="Create a deterministic tar.gz learning backup")
    p_create.add_argument("--out", type=Path, default=None)
    p_create.add_argument("--profile", choices=("weights-only", "full-learning"), default="weights-only")
    p_create.add_argument("--model-family", default=None)
    p_create.add_argument("--include-cache", action="store_true")
    p_create.add_argument("--learning-root", type=Path, default=layout.resolve_learning_root())
    p_create.add_argument("--extensions-root", type=Path, default=backup.DEFAULT_EXTENSIONS_ROOT)
    p_create.add_argument("--include-extension-weights", action="store_true")
    p_create.add_argument("--backup-epoch", type=int, default=None)

    p_insp = bak_sub.add_parser("inspect", help="Verify backup manifest and SHA-256 checksums without restoring")
    p_insp.add_argument("archive", type=Path)

    p_rest = bak_sub.add_parser("restore", help="Restore a verified learning backup with anti-downgrade guard")
    p_rest.add_argument("archive", type=Path)
    p_rest.add_argument("--target-root", type=Path, default=layout.resolve_learning_root())
    p_rest.add_argument("--validation-snapshots", type=Path, default=Path("corpus/snapshots"))
    p_rest.add_argument("--dry-run", action="store_true")
    p_rest.add_argument("--allow-downgrade", action="store_true")
    p_rest.add_argument("--reason", default="")


def _cmd_check_env(args: argparse.Namespace) -> int:
    rep = repro.verify_reproducibility(env_dir=args.env_dir, require_python_pins=not args.no_python_pins)
    _print_json(rep)
    return 0 if rep["ok"] else 1


def _cmd_intake(args: argparse.Namespace) -> int:
    if args.register_file is not None:
        if not args.family_id or not args.category:
            _print_json({"ok": False, "error": "register_requires_family_id_and_category"})
            return 2
        try:
            dev_cohort_intake.register_dev_document(
                args.dev_cohort,
                args.register_file,
                family_id=args.family_id,
                category=args.category,
                validation_snapshots_dir=args.validation_snapshots,
                notes=args.notes,
            )
        except ValueError as exc:
            _print_json({"ok": False, "error": str(exc)})
            return 2
    rep = dev_cohort_intake.inspect_dev_cohort(
        args.dev_cohort,
        validation_snapshots_dir=args.validation_snapshots,
        synthetic_dir=args.synthetic_dir,
    )
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(rep, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if args.md_out is not None:
        args.md_out.parent.mkdir(parents=True, exist_ok=True)
        args.md_out.write_text(dev_cohort_intake.render_taxonomy_markdown(rep), encoding="utf-8")
    _print_json(rep)
    return 0 if rep["cohort_isolation_ok"] else 2


def _cmd_list_models(_args: argparse.Namespace) -> int:
    reg = default_trainer_registry()
    _print_json({"schema": "trainer-registry/1", "models": reg.describe_all()})
    return 0


def _cmd_run_spec(args: argparse.Namespace) -> int:
    spec = TrainingSpec.from_json_file(args.spec)
    rep = pipeline.run_experiment(spec, args.workspace)
    _print_json(rep)
    return 0 if not rep["promotion"]["blocking_reasons"] else 1


def _cmd_cycle(args: argparse.Namespace) -> int:
    rep = pipeline.cmd_cycle(
        args.bundle,
        args.workspace,
        branch=args.branch,
        purpose=args.purpose,
        base_file=args.base_file,
        threshold=args.threshold,
        verify_rollback=args.verify_rollback,
        env_dir=args.env_dir,
        tess_dir=args.tess_dir,
        allow_system_python=bool(args.allow_system_python),
    )
    _print_json(rep)
    return 0 if rep["evaluate"]["offloading"]["admitted"] else 1


def _dispatch_simple(args: argparse.Namespace) -> dict | None:
    if args.command == "check-gold":
        return pipeline.evaluate_gold_training_readiness(
            args.validation_snapshots,
            train_snapshots_dir=args.train_snapshots,
            synthetic_count=args.synthetic_count,
            synthetic_dir=args.synthetic_dir,
            allow_model_verified_silver=args.allow_model_verified_silver,
        )
    if args.command == "generate-synthetic":
        return dev_cohort.generate_synthetic_crops(args.out, count=args.count, seed=args.seed)
    if args.command == "init-dev-cohort":
        return dev_cohort.init_dev_cohort(args.out, validation_snapshots_dir=args.validation_snapshots)
    if args.command == "export-dev-bundle":
        return dev_cohort.export_dev_bundle(
            args.train_snapshots,
            args.synthetic_dir,
            args.out,
            validation_snapshots_dir=args.validation_snapshots,
            unpacked_dir=args.unpacked_dir,
            purpose=args.purpose,
            processor=args.processor,
            allow_model_verified_silver=args.allow_model_verified_silver,
            full_verify=bool(args.full_verify),
        )
    if args.command == "train-synthetic":
        return synthetic_train.train_all_synthetic(
            synthetic_dir=args.synthetic_dir,
            models_dir=args.models_dir,
            validation_snapshots_dir=args.validation_snapshots,
            env_dir=args.env_dir,
        )
    if args.command == "build-tsr-dataset":
        return tsr_dataset.extract_tsr_edge_dataset_from_snapshots(
            args.train_snapshots,
            args.unpacked_dir,
            args.out,
            validation_snapshots_dir=args.validation_snapshots,
            allow_model_verified_silver=bool(args.allow_model_verified_silver),
            max_pages=args.max_pages,
            seed=int(args.seed),
        )
    if args.command == "export":
        return pipeline.cmd_export(args.bundle, args.workspace, purpose=args.purpose, processor=args.processor)
    if args.command == "train":
        return pipeline.cmd_train(
            args.bundle,
            args.workspace,
            branch=args.branch,
            dataset_sha=args.dataset,
            base_file=args.base_file,
            base_version_key=args.base_version,
            purpose=args.purpose,
            env_dir=args.env_dir,
            tess_dir=args.tess_dir,
            allow_system_python=bool(args.allow_system_python),
        )
    if args.command == "evaluate":
        return pipeline.cmd_evaluate(
            args.bundle,
            args.workspace,
            branch=args.branch,
            base_key=args.base_version,
            tuned_key=args.tuned_version,
            threshold=args.threshold,
            env_dir=args.env_dir,
            tess_dir=args.tess_dir,
            allow_system_python=bool(args.allow_system_python),
        )
    if args.command == "revoke":
        return pipeline.cmd_revoke_and_rollback(
            args.bundle,
            args.workspace,
            grant=args.grant,
            version_key=args.version,
            actor=args.actor,
        )
    return None


def _cmd_init_layout(args: argparse.Namespace) -> int:
    _print_json(layout.init_learning_layout(args.root))
    return 0


def _cmd_check_layout(args: argparse.Namespace) -> int:
    rep = layout.check_learning_layout(args.root)
    _print_json(rep)
    return 0 if rep["ok"] else 1


def _cmd_backup(args: argparse.Namespace) -> int:
    try:
        if args.backup_command == "create":
            policy = backup.BackupPolicy(
                profile=args.profile,
                include_extension_weights=bool(args.include_extension_weights),
                include_cache=bool(args.include_cache),
                model_family=args.model_family,
            )
            out_path = args.out or backup.default_backup_out_path(
                args.learning_root,
                profile=args.profile,
                model_family=args.model_family,
            )
            rep = backup.create_learning_backup(
                out_path,
                profile=args.profile,
                learning_root=args.learning_root,
                extensions_root=args.extensions_root,
                policy=policy,
                backup_epoch=args.backup_epoch,
            )
            _print_json(rep)
            return 0
        if args.backup_command == "inspect":
            _print_json(backup.inspect_learning_backup(args.archive))
            return 0
        restore_policy = backup.RestorePolicy(
            dry_run=bool(args.dry_run),
            allow_downgrade=bool(args.allow_downgrade),
            downgrade_reason=str(args.reason or ""),
        )
        rep = backup.restore_learning_backup(
            args.archive,
            target_root=args.target_root,
            validation_snapshots_dir=args.validation_snapshots,
            policy=restore_policy,
        )
        _print_json(rep)
        return 0
    except (backup.DowngradeBlockedError, ValueError) as exc:
        _print_json({"ok": False, "error": str(exc)})
        return 2


_HANDLERS: dict[str, Callable[[argparse.Namespace], int]] = {
    "init-layout": _cmd_init_layout,
    "check-layout": _cmd_check_layout,
    "check-env": _cmd_check_env,
    "intake-dev-cohort": _cmd_intake,
    "list-models": _cmd_list_models,
    "run-spec": _cmd_run_spec,
    "cycle": _cmd_cycle,
    "backup": _cmd_backup,
}


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    handler = _HANDLERS.get(args.command)
    if handler is not None:
        return handler(args)
    result = _dispatch_simple(args)
    if result is not None:
        _print_json(result)
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
