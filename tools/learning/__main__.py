"""CLI entrypoint: `python3 -B -m tools.learning <subcommand>`."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from . import pipeline, repro


def _print_json(data: dict) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tools.learning", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_env = sub.add_parser("check-env", help="Verify learning venv, Tesseract lock, tesstrain SHA, and bwrap")
    p_env.add_argument("--env-dir", type=Path, default=None)
    p_env.add_argument("--tess-root", type=Path, default=None)
    p_env.add_argument("--box-script", type=Path, default=None)
    p_env.add_argument("--no-tesstrain", action="store_true")

    p_exp = sub.add_parser("export", help="Export eligible reviewed amendments to a SHA-256 dataset")
    p_exp.add_argument("--bundle", type=Path, required=True)
    p_exp.add_argument("--workspace", type=Path, required=True)
    p_exp.add_argument("--purpose", default="general")
    p_exp.add_argument("--processor", required=True)

    p_tr = sub.add_parser("train", help="Run isolated bwrap training and register tuned model version")
    p_tr.add_argument("--bundle", type=Path, required=True)
    p_tr.add_argument("--workspace", type=Path, required=True)
    p_tr.add_argument("--branch", choices=("comma", "numbers"), required=True)
    p_tr.add_argument("--dataset", required=True)
    p_tr.add_argument("--purpose", default="general")
    p_tr.add_argument("--base-file", type=Path, default=None)
    p_tr.add_argument("--base-version", default=None)
    p_tr.add_argument("--env-dir", type=Path, default=None)
    p_tr.add_argument("--tess-dir", type=Path, default=None)
    p_tr.add_argument("--tesstrain-dir", type=Path, default=None)

    p_ev = sub.add_parser("evaluate", help="Evaluate base vs tuned inside bwrap and measure offloading")
    p_ev.add_argument("--bundle", type=Path, required=True)
    p_ev.add_argument("--workspace", type=Path, required=True)
    p_ev.add_argument("--branch", choices=("comma", "numbers"), required=True)
    p_ev.add_argument("--base-version", default=None)
    p_ev.add_argument("--tuned-version", default=None)
    p_ev.add_argument("--threshold", type=float, default=0.85)
    p_ev.add_argument("--env-dir", type=Path, default=None)
    p_ev.add_argument("--tess-dir", type=Path, default=None)

    p_rv = sub.add_parser("revoke", help="Revoke grant, disable impacted versions, and verify rollback")
    p_rv.add_argument("--bundle", type=Path, required=True)
    p_rv.add_argument("--workspace", type=Path, required=True)
    p_rv.add_argument("--grant", required=True)
    p_rv.add_argument("--version", required=True)
    p_rv.add_argument("--actor", default="operator")

    p_cy = sub.add_parser("cycle", help="Run check-env -> export -> train -> evaluate -> optional rollback")
    p_cy.add_argument("--bundle", type=Path, required=True)
    p_cy.add_argument("--workspace", type=Path, required=True)
    p_cy.add_argument("--branch", choices=("comma", "numbers"), required=True)
    p_cy.add_argument("--purpose", default="general")
    p_cy.add_argument("--base-file", type=Path, default=None)
    p_cy.add_argument("--threshold", type=float, default=0.85)
    p_cy.add_argument("--verify-rollback", action="store_true")
    p_cy.add_argument("--env-dir", type=Path, default=None)
    p_cy.add_argument("--tess-dir", type=Path, default=None)
    p_cy.add_argument("--tesstrain-dir", type=Path, default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "check-env":
        rep = repro.verify_reproducibility(
            env_dir=args.env_dir,
            tess_root=args.tess_root,
            box_script=args.box_script,
            require_tesstrain=not args.no_tesstrain,
        )
        _print_json(rep)
        return 0 if rep["ok"] else 1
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
                tesstrain_dir=args.tesstrain_dir,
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
            tesstrain_dir=args.tesstrain_dir,
        )
        _print_json(rep)
        return 0 if rep["evaluate"]["offloading"]["admitted"] else 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
