"""One disposable installation. Only the supervisor can launch local OCR and revoke access."""
from collections import Counter
import json
import os
import resource
import time
from pathlib import Path
import shutil
import subprocess
import sys

from adapters.host.client import HOST, LOCAL, read
from adapters.ocr.engines.local import serve
from benchmarks.storage import batch
from benchmarks.ocr.measure_pdf import track_workers
from benchmarks.corpus import ROOT, check, prepare
from benchmarks.corpus.run import PROJECT, app, output, memory
from ops.scratch import Scratch
from ops.volumes import compose, fresh, IMAGES


def trial(folder):
    for name in ("FS_LOCAL", "FS_HOST", "FS_CLIENT_USER", "FS_RUNTIME", "FS_ALLOWED_PATHS"):
        os.environ.pop(name, None)
    root = prepare()
    source = folder/"pdf"
    source.mkdir()
    for path in [*(root/"common").glob("*.pdf"), *(root/"estimates").glob("*.pdf")]:
        shutil.copyfile(path, source/path.name)
    check(len(list(source.iterdir())) == 13, "inventory")
    sock = folder/"ocr.sock"
    override = folder/"trial.json"
    override.write_text(json.dumps({
        "services": {
            "app": {
                "environment": {"FS_OCR_SOCKET": "/run/fasynthes/ocr.sock"},
                "volumes": [f"{sock}:/run/fasynthes/ocr.sock:ro"],
            }
        }
    }))
    fresh(PROJECT)
    print(PROJECT, IMAGES, flush=True)
    track_workers()
    with serve(sock) as stats:
        def cpu():
            r = resource.getrusage(resource.RUSAGE_SELF)
            return r.ru_utime+r.ru_stime
        try:
            def stack(*args):
                compose(PROJECT, "-f", override, *args, stdout=subprocess.DEVNULL)
            stack("up", "-d", "--wait")
            first = []
            for turn in range(2):
                if turn:
                    stack("restart", "app")
                    stack("up", "-d", "--wait", "--no-deps", "app")
                cmd = [sys.executable, "-Bum", "ops.batch", "--project", PROJECT, "--directory", source]
                before = cpu(), time.monotonic()
                proc = subprocess.run(cmd, stdout=subprocess.PIPE, text=True, timeout=1800)
                if not turn:
                    costs = dict(cpu_s=round(cpu()-before[0], 3), seconds=round(time.monotonic()-before[1],3))
                export = Path(proc.stdout.splitlines()[0])
                print(export, len(stats), flush=True)
                _, rows = batch.read_run(export)
                print(Counter((row["stage"], row["reason"]) for row in rows), stats[:2], flush=True)
                check(proc.returncode == 2 and len(rows) == 13 and app("verify-store") is True, "store")
                check(len(stats) == 34 and all("error" not in s for s in stats), "workers")
                check(all(row["state"] == "partial" and row["replay"] == bool(turn) for row in rows), "receipt")
                row, = (r for r in rows if r["path"] == "EST-PDF-SCAN-003.pdf")
                points = {}
                with (export/row["details"]).open("rb") as stream:
                    for line in stream:
                        for item in json.loads(line)["items"]:
                            if item["address"]["part"] == "ocr3":
                                points.setdefault(item["value"]["observation"]["kind"], item)
                check(points.keys() >= {"region","placement","table","line","cell","word"}, "scan page")
                for item in points.values():
                    query = {"address": item["address"]}
                    check(read(LOCAL, row["receipt"], query)["item"] == item, "point")
                    read(HOST, row["receipt"], query, error="Denied")
                if turn:
                    for previous, current in zip(first, rows, strict=True):
                        check(current == dict(previous, seconds=current["seconds"], replay=True), "restart")
                first = rows
            output("exec", "-T", "policy", "/fasynthes", "revoke", "local/document/"+row["id"]+"/1")
            read(LOCAL, row["receipt"], query, error="offline")
            check(app("reconcile")["epoch"] == 2, "reconciliation")
            read(LOCAL, row["receipt"], query, error="Denied")
            print(json.dumps(dict(**costs, engine_cpu_s=round(sum(s["engine_cpu_s"] for s in stats),3), page_calls=len(stats), points=len(points), restart=True, revoked=True,
                                  bytes=sum(s["bytes"] for s in stats), peak_kib=max(s["peak_kib"] for s in stats),
                                  app_peak=memory("app"), db_peak=memory("db"))))
        finally:
            stack("down", "-v")


if __name__ == "__main__":
    with Scratch() as tmp:
        trial(Path(tmp))
