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
from tests.verify.verify_batch import rows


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
        first = {}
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
            check(proc.returncode == 2, "batch exit")
            (row,) = rows(Path(proc.stdout.splitlines()[0]))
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
                path = Path(proc.stdout.splitlines()[0]) / row["details"]
                offline = os.getenv("FS_OCR_TRIAL") == "1"
                check(len(row["parts"]) == (26 if offline else 13), "inventory")
                with path.open() as stream:
                    for n, line in enumerate(stream, 1):
                        page = json.loads(line)
                        if offline and n > 13:
                            check(
                                page["part"]["reason"] == "ocr_unavailable"
                                and page["part"]["id"] == f"ocr{n - 13}"
                                and not page["items"],
                                "offline",
                            )
                            continue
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
                        if n in (1, 13):
                            check(
                                read(LOCAL, row["receipt"], {"address": item["address"]})["item"] == item, "point read"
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
