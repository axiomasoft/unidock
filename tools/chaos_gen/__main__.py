"""CLI entry point for tools.chaos_gen."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from tools.chaos_gen.generator import SingleSourceChaosGenerator


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Domain-neutral synthetic chaos generator.")
    parser.add_argument("--profile", choices=("ci-daily", "nightly-500p"), default="ci-daily")
    parser.add_argument("--count", type=int, default=200)
    parser.add_argument("--seed", type=int, default=20261224)
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--verify-only", action="store_true")
    args = parser.parse_args(argv)

    profile = "nightly_500p" if args.profile == "nightly-500p" else "ci_daily"
    out_dir = None if args.verify_only else args.out
    gen = SingleSourceChaosGenerator(master_seed=args.seed)
    report = gen.generate_batch(count=args.count, profile=profile, out_dir=out_dir)
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report["ok"] else 2


if __name__ == "__main__":
    sys.exit(main())
