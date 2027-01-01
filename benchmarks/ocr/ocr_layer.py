"""One disposable installation. Only the supervisor can launch local OCR and revoke access."""

import json
import os
import resource
import shutil
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

from adapters.host.client import HOST, LOCAL, read
from adapters.ocr.service.local import serve
from adapters.ocr.service.socket_server import RequestTotals
from benchmarks.corpus import check, prepare
from benchmarks.corpus.run import PROJECT, app, memory, output
from benchmarks.ocr.measure_pdf import track_workers
from benchmarks.storage import batch
from ops.scratch import Scratch
from ops.volumes import IMAGES, compose, fresh


def _find_rich_ocr_part(export: Path, rows: list[dict]):
    required = {"region", "placement", "table", "line", "cell", "word"}
    for row in rows:
        by_part: dict[str, dict[str, dict]] = {}
        with (export / row["details"]).open("rb") as stream:
            for line in stream:
                for item in json.loads(line)["items"]:
                    part = item["address"]["part"]
                    kind = item["value"]["observation"]["kind"]
                    by_part.setdefault(part, {}).setdefault(kind, item)
        for part, points in by_part.items():
            if points.keys() >= required:
                return row, part, points
    return None, None, {}


def _worker_metrics(totals: RequestTotals) -> dict:
    check(totals.calls > 0 and totals.errors == 0, "workers")
    return dict(
        engine_cpu_s=float(round(totals.engine_cpu_s, 3)),  # Existing numeric JSON output.
        page_calls=totals.calls,
        bytes=totals.bytes,
        peak_kib=totals.peak_kib,
    )


def trial(folder):
    for name in ("FS_LOCAL", "FS_HOST", "FS_CLIENT_USER", "FS_RUNTIME", "FS_ALLOWED_PATHS"):
        os.environ.pop(name, None)
    root = prepare()
    source = folder / "pdf"
    source.mkdir()
    pdf_paths = [*(root / "common").glob("*.pdf"), *(root / "estimates").glob("*.pdf")]
    check(bool(pdf_paths), "inventory")
    for path in pdf_paths:
        shutil.copyfile(path, source / path.name)
    expected_count = len(pdf_paths)
    sock = folder / "ocr.sock"
    override = folder / "trial.json"
    override.write_text(
        json.dumps(
            {
                "services": {
                    "app": {
                        "environment": {"FS_OCR_SOCKET": "/run/unidock/ocr.sock"},
                        "volumes": [f"{sock}:/run/unidock/ocr.sock:ro"],
                    }
                }
            }
        )
    )
    fresh(PROJECT)
    print(PROJECT, IMAGES, flush=True)
    track_workers()
    with serve(sock) as stats:

        def cpu():
            r = resource.getrusage(resource.RUSAGE_SELF)
            return r.ru_utime + r.ru_stime

        try:

            def stack(*args):
                compose(PROJECT, "-f", override, *args, stdout=subprocess.DEVNULL)

            stack("up", "-d", "--wait")
            first: list[dict[str, object]] = []
            for turn in range(2):
                if turn:
                    stack("restart", "app")
                    stack("up", "-d", "--wait", "--no-deps", "app")
                cmd = [sys.executable, "-Bum", "ops.batch", "--project", PROJECT, "--directory", source]
                before = cpu(), time.monotonic()
                proc = subprocess.run(cmd, stdout=subprocess.PIPE, text=True, timeout=1800)  # noqa: S603
                if not turn:
                    costs = dict(cpu_s=round(cpu() - before[0], 3), seconds=round(time.monotonic() - before[1], 3))
                export = Path(proc.stdout.splitlines()[0])
                print(export, stats.totals.calls, flush=True)
                _, rows = batch.read_run(export)
                print(Counter((row["stage"], row["reason"]) for row in rows), stats[:2], flush=True)
                check(proc.returncode == 2 and len(rows) == expected_count and app("verify-store") is True, "store")
                _worker_metrics(stats.totals)
                check(all(row["state"] == "partial" and row["replay"] == bool(turn) for row in rows), "receipt")
                row, part_id, points = _find_rich_ocr_part(export, rows)
                check(row is not None and part_id is not None, "rich ocr page")
                for item in points.values():
                    query = {"address": item["address"]}
                    check(read(LOCAL, row["receipt"], query)["item"] == item, "point")
                    read(HOST, row["receipt"], query, error="Denied")
                if turn:
                    for previous, current in zip(first, rows, strict=True):
                        check(current == dict(previous, seconds=current["seconds"], replay=True), "restart")
                first = rows
            output("exec", "-T", "policy", "/unidock", "revoke", "local/document/" + row["id"] + "/1")
            read(LOCAL, row["receipt"], query, error="offline")
            check(app("reconcile")["epoch"] == 2, "reconciliation")
            read(LOCAL, row["receipt"], query, error="Denied")
            print(
                json.dumps(
                    dict(
                        **costs,
                        **_worker_metrics(stats.totals),
                        points=len(points),
                        part=part_id,
                        restart=True,
                        revoked=True,
                        app_peak=memory("app"),
                        db_peak=memory("db"),
                    )
                )
            )
        finally:
            stack("down", "-v")


if __name__ == "__main__":
    with Scratch() as tmp:
        trial(Path(tmp))
