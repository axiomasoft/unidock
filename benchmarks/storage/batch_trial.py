"""One disposable D18 installation. Keep only the private batch exports."""

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from benchmarks.corpus import check, prepare
from benchmarks.corpus.run import PROJECT, app, output
from benchmarks.storage import batch
from ops.scratch import Scratch
from ops.volumes import compose, fresh


def trial(selection, folder, *, input_file: Path | None = None):
    for name in ("FS_LOCAL", "FS_HOST", "FS_CLIENT_USER", "FS_RUNTIME", "FS_ALLOWED_PATHS"):
        os.environ.pop(name, None)
    if selection == "pool_extended":
        os.environ["FS_RUNTIME"] = json.dumps(dict(local_capacity_bytes=32 << 20))
    if selection in ("single", "scan", "pdf"):
        root = prepare()
        source = folder / "input"
        source.mkdir()
        if selection in ("single", "scan"):
            if input_file is not None:
                paths = [input_file]
            else:
                candidates = sorted(root.rglob("*.pdf"))
                check(bool(candidates), "no pdf found")
                paths = [candidates[0]]
        else:
            paths = [*(root / "common").glob("*.pdf"), *(root / "estimates").glob("*.pdf")]
        check(bool(paths), "inventory")
        for path in paths:
            shutil.copyfile(path, source / path.name)
        cmd = [sys.executable, "-Bum", "ops.batch", "--project", PROJECT, "--directory", source]
    else:
        cmd = [sys.executable, "-Bum", "benchmarks.corpus", "batch", "--project", PROJECT]
    if selection == "defer_pdf":
        cmd.append("--defer-pdf")
    fresh(PROJECT)
    try:
        output("up", "-d", "--wait")
        for turn in range(1 if selection == "pool_extended" else 2):
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, text=True, timeout=3600)  # noqa: S603
            check(proc.returncode == 2, "expected partial batch")
            export = Path(proc.stdout.splitlines()[0])
            print(export, flush=True)
            _, rows = batch.read_run(export)
            check(
                app("verify-store") is True
                and all(
                    row["state"] != "unavailable" and row["replay"] == bool(turn and row["receipt"]) for row in rows
                ),
                "receipt or store",
            )
            if selection in ("pdf", "scan"):
                check(
                    len(rows) == len(paths)
                    and all(row["format"] == "pdf" and row["state"] == "partial" for row in rows),
                    "PDF profile",
                )
            if selection == "defer_pdf":
                check(len(rows) == 71 and sum(bool(r["receipt"]) for r in rows) >= 53, "deferred inventory")
            if selection == "pool_extended":
                subprocess.run(  # noqa: S603
                    [sys.executable, "-Bum", "tests.verify.verify_reader_points", export, "--project", PROJECT],
                    check=True,
                )
    finally:
        compose(PROJECT, "down", "-v")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("selection", choices=["single", "scan", "pdf", "pool_default", "pool_extended", "defer_pdf"])
    parser.add_argument("--file", type=Path, default=None, help="Optional input PDF for single/scan mode")
    args = parser.parse_args()
    with Scratch() as tmp:
        trial(args.selection, Path(tmp), input_file=args.file)
