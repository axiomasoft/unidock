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
from adapters.ocr.service.socket_server import RequestTotals, max_ocr_pages
from benchmarks.corpus import check, prepare
from benchmarks.corpus.run import PROJECT, app, memory, output
from benchmarks.ocr.measure_pdf import track_workers
from benchmarks.storage import batch
from ops.scratch import Scratch
from ops.volumes import IMAGES, compose, fresh


def _run_pages(export: Path, rows: list[dict], limit: int):
    for row in rows:
        count = 0
        with (export / row["details"]).open("rb") as stream:
            for count, line in enumerate(stream, 1):
                page = json.loads(line)
                check(page["part"]["reason"] == "pdf_structure_only", "unexpected inline OCR")
                (item,) = page["items"]
                check(item["value"]["page"] == count and item["address"]["snap"] == row["snap"], "structural page")
                if count > limit:
                    continue
                # Allow the coordinator to enforce its own bounded page deadline first.
                status = app("library", "local", "ocr", "run", row["snap"], str(count), timeout=330)
                check(
                    status["state"] == "done"
                    and status["address"] == item["address"]
                    and status["page"] == count
                    and status["layer"] == "ocr"
                    and status["quality"] == "silver"
                    and len(status["method"]) == len(status["sha256"]) == 64,
                    "OCR publication",
                )
                yield status
        check(count == row["items"] and count > 0, "missing structural pages")


def _selector(status: dict):
    return status["address"]["snap"], str(status["page"]), status["method"]


def _points(status: dict) -> dict[str, dict]:
    points: dict[str, dict] = {}
    start = 1
    while True:
        reply = app("library", "local", "ocr", "read", *_selector(status), str(start))
        check(all(reply[key] == value for key, value in status.items()), "OCR page changed")
        check(1 <= len(reply["items"]) <= 128, "empty or oversized OCR chunk")
        for item in reply["items"]:
            check(item["row"] == start and item["method"] == status["method"], "OCR row identity")
            points.setdefault(item["observation"]["kind"], item)
            start += 1
        if reply["next"] is None:
            return points
        check(reply["next"] == start <= 65536, "OCR continuation")


def _expect_denied(source: str, status: dict):
    try:
        app("library", source, "ocr", "read", *_selector(status))
    except subprocess.CalledProcessError as error:
        check(not error.stdout and "Error: Denied" in error.stderr.splitlines(), "unexpected failure during denial")
        return
    raise ValueError("unauthorized OCR read")


def _verify_points(rows: list[dict], pages: list[dict]):
    required = {"region", "placement", "table", "line", "cell", "word"}
    for status in pages:
        points = _points(status)
        if not points.keys() >= required:
            continue
        row = next(row for row in rows if row["snap"] == status["address"]["snap"])
        query = {"address": status["address"]}
        structural = read(LOCAL, row["receipt"], query, project=PROJECT)["item"]
        check(structural["address"] == status["address"] and structural["value"]["page"] == status["page"], "point")
        read(HOST, row["receipt"], query, error="Denied", project=PROJECT)
        _expect_denied("host", status)
        for item in points.values():
            reply = app("library", "local", "ocr", "read", *_selector(status), str(item["row"]))
            check(reply["items"][0] == item and reply["sha256"] == status["sha256"], "OCR point")
        return row, status, len(points)
    raise ValueError("rich OCR page missing")


def _worker_metrics(totals: RequestTotals) -> dict:
    check(totals.calls > 0 and totals.errors == 0, "workers")
    return dict(
        engine_cpu_s=float(round(totals.engine_cpu_s, 3)),  # Existing numeric JSON output.
        page_calls=totals.calls,
        bytes=totals.bytes,
        peak_kib=totals.peak_kib,
    )


def _trial_inputs(folder: Path, limit: int):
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
                        "environment": {
                            "FS_OCR_PAGE_TIMEOUT_S": os.environ.get("FS_OCR_PAGE_TIMEOUT_S", "42"),
                            "FS_OCR_SOCKET": "/run/unidock/ocr.sock",
                            "FS_RUNTIME": json.dumps({"synthesis": {"pdf_ocr_enabled": True, "ocr_max_pages": limit}}),
                        },
                        "volumes": [f"{sock}:/run/unidock/ocr.sock:ro"],
                    }
                }
            }
        )
    )
    return source, expected_count, sock, override


def trial(folder: Path):
    limit = min(max_ocr_pages(), 2000)
    source, expected_count, sock, override = _trial_inputs(folder, limit)
    fresh(PROJECT)
    print(PROJECT, IMAGES, flush=True)
    track_workers()
    with serve(sock, group_shared=True) as stats:
        # Restrict the private bind-mounted socket to the installation's IPC group.
        os.chown(sock, -1, int(LOCAL.split(":")[1]))

        def cpu():
            r = resource.getrusage(resource.RUSAGE_SELF)
            return r.ru_utime + r.ru_stime

        try:

            def stack(*args):
                compose(PROJECT, "-f", override, *args, stdout=subprocess.DEVNULL)

            stack("up", "-d", "--wait")
            first: list[dict[str, object]] = []
            saved: list[dict] = []
            for turn in range(2):
                if turn:
                    stack("restart", "app")
                    stack("up", "-d", "--wait", "--no-deps", "app")
                cmd = [
                    sys.executable,
                    "-Bum",
                    "ops.batch",
                    "--project",
                    PROJECT,
                    "--directory",
                    source,
                    "--out",
                    folder / "results",
                ]
                before = cpu(), time.monotonic()
                proc = subprocess.run(cmd, stdout=subprocess.PIPE, text=True, timeout=1800)  # noqa: S603
                export = Path(proc.stdout.splitlines()[0])
                _, rows = batch.read_run(export)
                print(Counter((row["stage"], row["reason"]) for row in rows), flush=True)
                check(proc.returncode == 2 and len(rows) == expected_count and app("verify-store") is True, "store")
                check(all(row["state"] == "partial" and row["replay"] == bool(turn) for row in rows), "receipt")
                check(stats.totals.calls == len(saved), "implicit OCR during build")
                pages = list(_run_pages(export, rows, limit))
                _worker_metrics(stats.totals)
                check(stats.totals.calls == len(pages), "duplicate or missing page requests")
                if turn:
                    check(pages == saved, "OCR restart")
                    for previous, current in zip(first, rows, strict=True):
                        check(current == dict(previous, seconds=current["seconds"], replay=True), "restart")
                else:
                    costs = dict(cpu_s=round(cpu() - before[0], 3), seconds=round(time.monotonic() - before[1], 3))
                    first, saved = rows, pages
                row, status, point_count = _verify_points(rows, pages)
            query = {"address": status["address"]}
            output("exec", "-T", "policy", "/unidock", "revoke", "local/document/" + row["id"] + "/1")
            read(LOCAL, row["receipt"], query, error="offline", project=PROJECT)
            check(app("reconcile")["epoch"] == 2, "reconciliation")
            read(LOCAL, row["receipt"], query, error="Denied", project=PROJECT)
            _expect_denied("local", status)
            print(
                json.dumps(
                    dict(
                        **costs,
                        **_worker_metrics(stats.totals),
                        points=point_count,
                        part=status["address"]["part"],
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
