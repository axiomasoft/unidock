"""Measure large direct inputs on disposable installations before and after restart."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from benchmarks.corpus import ROOT, check, prepare
from benchmarks.corpus_run import PROJECT, app, memory, output, sql
from ops.scratch import Scratch
from ops.volumes import compose, fresh
from tests.verify_batch import rows


def exercise(root, filename, size, accepted):
    source = root / "input"
    source.mkdir()
    original = prepare() / "estimates" / filename
    check(original.stat().st_size == size, "fixture")
    shutil.copyfile(original, source / filename)
    fresh(PROJECT)
    try:
        output("up", "-d", "--wait")
        results = []
        for turn in range(2):
            if turn:
                output("stop", "app")
                output("up", "-d", "--wait", "app")
            proc = subprocess.run([sys.executable, "-Bu", ROOT/"ops/batch.py", "--project", PROJECT,
                                   "--directory", source, "--out", root/"results"],
                                  capture_output=True, text=True, timeout=180)
            check(proc.returncode == 2, "batch exit")
            row, = rows(Path(proc.stdout.splitlines()[0]))
            if accepted:
                check(row["stage"] == "read" and row["items"] == 110 and row["format"] == "gsfx"
                      and row["replay"] == bool(turn), "large GSFX")
            else:
                check(row["stage"] == "ingest" and row["reason"] == "unsupported"
                      and not row["receipt"], "scan must reach reader")
            if turn:
                check(row == dict(first, seconds=row["seconds"], replay=accepted), "restart")
            else:
                first = row
            check(app("verify-store") is True and sql("SELECT count(*) FROM revision") == str(int(accepted)),
                  "original storage")
            retained = int(sql("SELECT coalesce(sum(bytes),0) FROM blob"))
            check(retained == (size if accepted else 0), "retained original bytes")
            results.append(dict(seconds=row["seconds"], app_peak=memory("app"), db_peak=memory("db"),
                                original_bytes=retained,
                                database_bytes=int(sql("SELECT pg_database_size('fs')"))))
        print("PASS", filename, json.dumps(results))
    finally:
        compose(PROJECT, "down", "-v")


if __name__ == "__main__":
    for name in ("FS_LOCAL", "FS_HOST", "FS_CLIENT_USER", "FS_RUNTIME"):
        os.environ.pop(name, None)
    with Scratch() as root:
        exercise(Path(root), "EST-GSFX-LSR-001.gsfx", 6240192, True)
    with Scratch() as root:
        exercise(Path(root), "EST-PDF-SCAN-003.pdf", 10156273, False)
