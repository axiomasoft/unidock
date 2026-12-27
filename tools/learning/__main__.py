"""CLI entrypoint: `python3 -B -m tools.learning <subcommand>`."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from . import dev_cohort, dev_cohort_intake, pipeline, repro, synthetic_train


def _print_json(data: dict) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tools.learning", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_env = sub.add_parser("check-env", help="Verify learning manifests, python pins, and bwrap")
    p_env.add_argument("--env-dir", type=Path, default=None)
    p_env.add_argument("--no-python-pins", action="store_true")

    p_gold = sub.add_parser("check-gold", help="Check gold_verified Readiness Gate and cohort isolation")
    p_gold.add_argument("--validation-snapshots", type=Path, default=Path("corpus/snapshots"))
    p_gold.add_argument("--train-snapshots", type=Path, default=None)
    p_gold.add_argument("--synthetic-count", type=int, default=0)
    p_gold.add_argument("--synthetic-dir", type=Path, default=None)
    p_gold.add_argument("--allow-model-verified-silver", action="store_true")

    p_syn = sub.add_parser("generate-synthetic", help="Generate deterministic 48x192 RGB synthetic crops outside Git")
    p_syn.add_argument("--out", type=Path, default=Path("target/learning/synthetic"))
    p_syn.add_argument("--count", type=int, default=5000)
    p_syn.add_argument("--seed", type=int, default=20261224)

    p_init = sub.add_parser("init-dev-cohort", help="Initialize isolated development cohort workspace disjoint from validation")
    p_init.add_argument("--out", type=Path, default=Path("target/learning/dev-cohort"))
    p_init.add_argument("--validation-snapshots", type=Path, default=Path("corpus/snapshots"))

    p_in = sub.add_parser("intake-dev-cohort", help="Validate D15 non-overlap, register dev docs, and emit hard-case taxonomy report")
    p_in.add_argument("--dev-cohort", type=Path, default=Path("target/learning/dev-cohort"))
    p_in.add_argument("--validation-snapshots", type=Path, default=Path("corpus/snapshots"))
    p_in.add_argument("--synthetic-dir", type=Path, default=Path("target/learning/synthetic"))
    p_in.add_argument("--register-file", type=Path, default=None)
    p_in.add_argument("--family-id", default=None)
    p_in.add_argument("--category", default=None)
    p_in.add_argument("--notes", default="")
    p_in.add_argument("--out", type=Path, default=None)
    p_in.add_argument("--md-out", type=Path, default=None)

    p_eb = sub.add_parser("export-dev-bundle", help="Export human-approved development cohort into a D15 bundle.json")
    p_eb.add_argument("--train-snapshots", type=Path, required=True)
    p_eb.add_argument("--unpacked-dir", type=Path, default=None)
    p_eb.add_argument("--synthetic-dir", type=Path, default=Path("target/learning/synthetic"))
    p_eb.add_argument("--validation-snapshots", type=Path, default=Path("corpus/snapshots"))
    p_eb.add_argument("--out", type=Path, default=Path("target/learning/dev-bundle"))
    p_eb.add_argument("--purpose", default="general")
    p_eb.add_argument("--processor", default="critic_v2")
    p_eb.add_argument("--allow-model-verified-silver", action="store_true")

    p_ts = sub.add_parser("train-synthetic", help="Train tsr_edges and MultiTaskCellCriticV2 strictly on synthetic data in Contour A bwrap")
    p_ts.add_argument("--synthetic-dir", type=Path, default=Path("target/learning/synthetic"))
    p_ts.add_argument("--models-dir", type=Path, default=Path("target/learning/models"))
    p_ts.add_argument("--validation-snapshots", type=Path, default=Path("corpus/snapshots"))
    p_ts.add_argument("--env-dir", type=Path, default=Path("target/learning/env"))

    p_exp = sub.add_parser("export", help="Export eligible reviewed amendments to a SHA-256 dataset")
    p_exp.add_argument("--bundle", type=Path, required=True)
    p_exp.add_argument("--workspace", type=Path, required=True)
    p_exp.add_argument("--purpose", default="general")
    p_exp.add_argument("--processor", required=True)

    p_tr = sub.add_parser("train", help="Run isolated Contour A/B training and register tuned version")
    p_tr.add_argument("--bundle", type=Path, required=True)
    p_tr.add_argument("--workspace", type=Path, required=True)
    p_tr.add_argument("--branch", choices=("critic_v2", "l1_lora"), required=True)
    p_tr.add_argument("--dataset", required=True)
    p_tr.add_argument("--purpose", default="general")
    p_tr.add_argument("--base-file", type=Path, default=None)
    p_tr.add_argument("--base-version", default=None)
    p_tr.add_argument("--env-dir", type=Path, default=None)
    p_tr.add_argument("--tess-dir", type=Path, default=None)

    p_ev = sub.add_parser("evaluate", help="Evaluate base vs tuned inside bwrap and measure offloading")
    p_ev.add_argument("--bundle", type=Path, required=True)
    p_ev.add_argument("--workspace", type=Path, required=True)
    p_ev.add_argument("--branch", choices=("critic_v2", "l1_lora"), required=True)
    p_ev.add_argument("--base-version", default=None)
    p_ev.add_argument("--tuned-version", default=None)
    p_ev.add_argument("--threshold", type=float, default=0.85)
    p_ev.add_argument("--env-dir", type=Path, default=None)
    p_ev.add_argument("--tess-dir", type=Path, default=None)

    p_rv = sub.add_parser("revoke", help="Exact Unlearning by family_id, catalog_epoch++, and rollback")
    p_rv.add_argument("--bundle", type=Path, required=True)
    p_rv.add_argument("--workspace", type=Path, required=True)
    p_rv.add_argument("--grant", required=True)
    p_rv.add_argument("--version", required=True)
    p_rv.add_argument("--actor", default="operator")

    p_cy = sub.add_parser("cycle", help="Run check-env -> export -> train -> evaluate -> optional rollback")
    p_cy.add_argument("--bundle", type=Path, required=True)
    p_cy.add_argument("--workspace", type=Path, required=True)
    p_cy.add_argument("--branch", choices=("critic_v2", "l1_lora"), required=True)
    p_cy.add_argument("--purpose", default="general")
    p_cy.add_argument("--base-file", type=Path, default=None)
    p_cy.add_argument("--threshold", type=float, default=0.85)
    p_cy.add_argument("--verify-rollback", action="store_true")
    p_cy.add_argument("--env-dir", type=Path, default=None)
    p_cy.add_argument("--tess-dir", type=Path, default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "check-env":
        rep = repro.verify_reproducibility(
            env_dir=args.env_dir,
            require_python_pins=not args.no_python_pins,
        )
        _print_json(rep)
        return 0 if rep["ok"] else 1
    if args.command == "check-gold":
        rep = pipeline.evaluate_gold_training_readiness(
            args.validation_snapshots,
            train_snapshots_dir=args.train_snapshots,
            synthetic_count=args.synthetic_count,
            synthetic_dir=args.synthetic_dir,
            allow_model_verified_silver=args.allow_model_verified_silver,
        )
        _print_json(rep)
        return 0
    if args.command == "generate-synthetic":
        _print_json(dev_cohort.generate_synthetic_crops(args.out, count=args.count, seed=args.seed))
        return 0
    if args.command == "init-dev-cohort":
        _print_json(dev_cohort.init_dev_cohort(args.out, validation_snapshots_dir=args.validation_snapshots))
        return 0
    if args.command == "intake-dev-cohort":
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
    if args.command == "export-dev-bundle":
        _print_json(
            dev_cohort.export_dev_bundle(
                args.train_snapshots,
                args.synthetic_dir,
                args.out,
                validation_snapshots_dir=args.validation_snapshots,
                unpacked_dir=args.unpacked_dir,
                purpose=args.purpose,
                processor=args.processor,
                allow_model_verified_silver=args.allow_model_verified_silver,
            )
        )
        return 0
    if args.command == "train-synthetic":
        _print_json(
            synthetic_train.train_all_synthetic(
                synthetic_dir=args.synthetic_dir,
                models_dir=args.models_dir,
                validation_snapshots_dir=args.validation_snapshots,
                env_dir=args.env_dir,
            )
        )
        return 0
    if args.command == "export":
        _print_json(
            pipeline.cmd_export(args.bundle, args.workspace, purpose=args.purpose, processor=args.processor)
        )
        return 0
    if args.command == "train":
        _print_json(
            pipeline.cmd_train(
                args.bundle,
                args.workspace,
                branch=args.branch,
                dataset_sha=args.dataset,
                base_file=args.base_file,
                base_version_key=args.base_version,
                purpose=args.purpose,
                env_dir=args.env_dir,
                tess_dir=args.tess_dir,
            )
        )
        return 0
    if args.command == "evaluate":
        _print_json(
            pipeline.cmd_evaluate(
                args.bundle,
                args.workspace,
                branch=args.branch,
                base_key=args.base_version,
                tuned_key=args.tuned_version,
                threshold=args.threshold,
                env_dir=args.env_dir,
                tess_dir=args.tess_dir,
            )
        )
        return 0
    if args.command == "revoke":
        _print_json(
            pipeline.cmd_revoke_and_rollback(
                args.bundle,
                args.workspace,
                grant=args.grant,
                version_key=args.version,
                actor=args.actor,
            )
        )
        return 0
    if args.command == "cycle":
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
        )
        _print_json(rep)
        return 0 if rep["evaluate"]["offloading"]["admitted"] else 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
