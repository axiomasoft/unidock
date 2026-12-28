#!/usr/bin/env python3
"""Apply idempotent core and optional extension SQL seeds without domain hardcoding."""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SEEDS_DIR = ROOT / "migrations" / "seeds"


def collect_seed_files(extension_paths: list[str]) -> list[Path]:
    files: list[Path] = []
    if SEEDS_DIR.is_dir():
        for entry in sorted(SEEDS_DIR.glob("*.sql")):
            if entry.is_symlink() or not entry.is_file():
                raise ValueError(f"invalid seed file: {entry}")
            files.append(entry)
    extensions_root = (ROOT / "extensions").resolve()
    for raw in extension_paths:
        target = Path(raw)
        if not target.is_absolute():
            target = ROOT / target
        if target.is_symlink():
            raise ValueError(f"symlink extension seed rejected: {target}")
        sql_path = target / "seed.sql" if target.is_dir() else target
        if sql_path.is_symlink() or not sql_path.is_file() or sql_path.suffix != ".sql":
            raise ValueError(f"invalid extension seed: {sql_path}")
        if not sql_path.resolve().is_relative_to(extensions_root):
            raise ValueError(f"extension seed outside extensions/: {raw}")
        files.append(sql_path)
    return files


def apply_seeds(
    socket: str,
    db: str = "fs",
    user: str = "postgres",
    extensions: list[str] | None = None,
    timeout: float = 60.0,
) -> list[Path]:
    psql_bin = shutil.which("psql")
    if psql_bin is None:
        raise FileNotFoundError("psql executable not found on PATH")
    files = collect_seed_files(extensions or [])
    for path in files:
        sql = path.read_text(encoding="utf-8")
        result = subprocess.run(  # noqa: S603
            [
                psql_bin,
                "-XAtq",
                "-v",
                "ON_ERROR_STOP=1",
                "-h",
                socket,
                "-U",
                user,
                "-d",
                db,
                "-f",
                "-",
            ],
            input=sql,
            text=True,
            capture_output=True,
            timeout=timeout,
        )
        if result.returncode != 0:
            raise RuntimeError(f"seed failed ({path}): {result.stderr.strip()}")
    return files


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Apply idempotent SQL seeds from migrations/seeds/ and optional extensions."
    )
    parser.add_argument("--socket", required=True, help="PostgreSQL Unix socket directory")
    parser.add_argument("--db", default="fs", help="Target database name (default: fs)")
    parser.add_argument("--user", default="postgres", help="PostgreSQL role (default: postgres)")
    parser.add_argument(
        "--with-extension",
        action="append",
        default=[],
        help="Path to extension directory containing seed.sql or a .sql seed file",
    )
    args = parser.parse_args(argv)
    applied = apply_seeds(
        socket=args.socket,
        db=args.db,
        user=args.user,
        extensions=args.with_extension,
    )
    for path in applied:
        try:
            label = str(path.resolve().relative_to(ROOT))
        except ValueError:
            label = str(path)
        print(f"seeded: {label}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
