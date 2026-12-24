"""Private GSFX replay on a disposable D18 installation."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from integrations.agelto.shadow import compare, shadow
from benchmarks import batch
from benchmarks.corpus import ROOT, check, prepare
from benchmarks.corpus_run import PROJECT, app, output, memory
from ops.scratch import Scratch
from ops.volumes import compose, fresh
from tests.verify_host_read import LOCAL, HOST, read


def trial(folder):
    for name in ("FS_LOCAL", "FS_HOST", "FS_CLIENT_USER", "FS_RUNTIME", "FS_ALLOWED_PATHS"):
        os.environ.pop(name, None)
    source = folder / "input"
    source.mkdir()
    for path in (prepare() / "estimates").glob("*.gsfx"):
        shutil.copyfile(path, source / path.name)
    check(len(list(source.iterdir())) == 2, "GSFX inventory")
    fresh(PROJECT)
    try:
        output("up", "-d", "--wait")
        first = []
        for turn in range(2):
            if turn:
                output("stop", "app")
                output("up", "-d", "--wait", "app")
            proc = subprocess.run([sys.executable, "-Bu", ROOT/"ops/batch.py", "--project", PROJECT,
                                   "--directory", source], capture_output=True, text=True, timeout=300)
            check(proc.returncode == 2, "batch exit")
            export = Path(proc.stdout.splitlines()[0])
            print(export, flush=True)
            _, rows = batch.read_run(export)
            check(len(rows) == 2 and app("verify-store") is True, "stored")
            for i, row in enumerate(rows):
                check(row["state"] == "partial" and row["format"] == "gsfx" and row["replay"] == bool(turn),
                      "unexpected result")
                with (export / row["details"]).open("rb") as stream:
                    items = [item for line in stream for item in json.loads(line)["items"]]
                check("catalog_v1" in items[0]["value"] and len(items) == row["items"], "layer")
                for item in (items[0], items[-1]):
                    query = {"address": item["address"]}
                    if not turn:
                        read(LOCAL, row["receipt"], query, lose=True)
                    actual = shadow(lambda r, q: read(LOCAL, r, q), row["receipt"], item["address"], enabled=True)
                    check(actual == compare(item), "shadow point replay")
                    read(HOST, row["receipt"], query, error="Denied")
                if turn:
                    check(row == dict(first[i], seconds=row["seconds"], replay=True), "restart")
            first = rows
            print(dict(items=sum(r["items"] for r in rows), seconds=sum(r["seconds"] for r in rows),
                       app_peak=memory("app"), db_peak=memory("db")))
    finally:
        compose(PROJECT, "down", "-v")


if __name__ == "__main__":
    with Scratch() as root:
        trial(Path(root))
