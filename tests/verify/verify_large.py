"""Measure large direct inputs on disposable installations before and after restart."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from adapters.host.client import LOCAL, read
from benchmarks.corpus import check, prepare
from benchmarks.corpus.run import PROJECT, app, memory, output, sql
from ops.scratch import Scratch
from ops.volumes import compose, fresh


def check_offline_page(address, number, turn):
    runtime = json.dumps({"synthesis": {"pdf_ocr_enabled": True}})

    def layer(op, *args):
        return json.loads(
            output(
                "exec",
                "-T",
                "-e",
                "FS_RUNTIME=" + runtime,
                "-e",
                "FS_OCR_SOCKET=/run/unidock/empty.sock",
                "app",
                "/unidock",
                "library",
                "local",
                "ocr",
                op,
                address["snap"],
                str(number),
                *args,
            )
        )

    initial = layer("list")
    check(initial["address"] == address and len(initial["versions"]) == turn, "offline inventory after restart")
    status = layer("run")
    check(
        status["state"] == "unavailable"
        and status["reason"] == "ocr_unavailable"
        and status["attempt"] == turn + 1
        and status["address"] == address
        and status["method"] == initial["method"]
        and status["quality"] == "silver"
        and status["sha256"] is None,
        "offline page status",
    )
    check(layer("read", status["method"]) == status and "items" not in status, "offline layer has no partial text")


def exercise(root, filename, size, fmt):
    source = root / "input"
    source.mkdir()
    original = prepare() / "estimates" / filename
    check(original.stat().st_size == size, "fixture")
    shutil.copyfile(original, source / filename)
    accepted = fmt != "pdf" or os.getenv("FS_PDF_STRUCTURE") == "1"
    fresh(PROJECT)
    try:
        output("up", "-d", "--wait")
        results = []
        first: dict[str, object] = {}
        for turn in range(2):
            if turn:
                output("stop", "app")
                output("up", "-d", "--wait", "app")
            proc = subprocess.run(  # noqa: S603
                [
                    sys.executable,
                    "-Bum",
                    "ops.batch",
                    "--project",
                    PROJECT,
                    "--directory",
                    source,
                    "--out",
                    root / "results",
                ],
                capture_output=True,
                text=True,
                timeout=180,
            )
            check(proc.returncode == 2 and bool(proc.stdout), f"batch exit {proc.returncode}")
            run = Path(proc.stdout.splitlines()[0])
            # This installation contains exactly one file, hence one JSON record.
            row = json.loads((run / "results.jsonl").read_bytes())
            if fmt == "gsfx":
                check(
                    row["stage"] == "read"
                    and row["items"] > 0
                    and row["format"] == "gsfx"
                    and row["replay"] == bool(turn),
                    "large GSFX",
                )
            elif not accepted:
                check(
                    row["stage"] == "ingest" and row["reason"] == "unsupported" and not row["receipt"], "disabled PDF"
                )
            else:
                check(
                    row["stage"] == "read"
                    and row["state"] == "partial"
                    and row["items"] == 13
                    and row["format"] == fmt
                    and row["replay"] == bool(turn),
                    "scan",
                )
                path = run / row["details"]
                offline = os.getenv("FS_OCR_TRIAL") == "1"
                check(len(row["parts"]) == 13, "structural inventory")
                with path.open() as stream:
                    for n, line in enumerate(stream, 1):
                        page = json.loads(line)
                        check(page["part"]["reason"] == "pdf_structure_only", "gap")
                        (item,) = page["items"]
                        data = item["value"]
                        (image,) = data["image_resources"]
                        check(
                            data["page"] == n
                            and data["rotate"] == 0
                            and (image["width"], image["height"]) == (2480, 3507),
                            "resource",
                        )
                        if offline:
                            check_offline_page(item["address"], n, turn)
                        if n in (1, 13):
                            check(
                                read(LOCAL, row["receipt"], {"address": item["address"]}, project=PROJECT)["item"]
                                == item,
                                "point read",
                            )
            if turn:
                check(row == dict(first, seconds=row["seconds"], replay=accepted), "restart")
            else:
                first = row
            check(
                app("verify-store") is True and sql("SELECT count(*) FROM lib_revision") == str(int(accepted)),
                "original storage",
            )
            retained = int(sql("SELECT coalesce(sum(bytes),0) FROM lib_blob"))
            check(retained == (size if accepted else 0), "retained original bytes")
            results.append(
                dict(
                    seconds=row["seconds"],
                    app_peak=memory("app"),
                    db_peak=memory("db"),
                    original_bytes=retained,
                    database_bytes=int(sql("SELECT pg_database_size('fs')")),
                )
            )
        print("PASS", filename, json.dumps(results))
    finally:
        compose(PROJECT, "down", "-v")


if __name__ == "__main__":
    for name in ("FS_LOCAL", "FS_HOST", "FS_CLIENT_USER", "FS_RUNTIME"):
        os.environ.pop(name, None)
    with Scratch() as root:
        exercise(Path(root), "EST-GSFX-LSR-001.gsfx", 6240192, "gsfx")
    with Scratch() as root:
        exercise(Path(root), "EST-PDF-SCAN-003.pdf", 10156273, "pdf")
