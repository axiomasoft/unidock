"""Deliver a local directory via D18."""

import argparse
import json
import os
import re
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

from adapters.batch.client import process
from adapters.batch.inventory import DIRECTORY, inventory, opened
from ops.volumes import IMAGES, ROOT, docker


def client(project):
    if not re.fullmatch("[a-z0-9][a-z0-9_-]*", project):
        raise ValueError("invalid project")
    volume = project + "_ipc"
    docker("volume", "inspect", volume, stdout=-1)
    image = docker("image", "inspect", "--format", "{{.Id}}", IMAGES[0], stdout=-1, text=True).stdout.strip()
    local = os.environ.get("FS_LOCAL", "11001:33:local")
    return [
        "docker",
        "run",
        "--rm",
        "-i",
        "--pull=never",
        "--network=none",
        "--log-driver=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--memory=512m",
        "--user",
        local.rsplit(":", 1)[0],
        "-e",
        "FS_LOCAL=" + local,
        "-e",
        "FS_HOST=" + os.environ.get("FS_HOST", "11002:33:host"),
        "-v",
        volume + ":/ipc:ro",
        image,
    ]


def summary(rows):
    states = Counter(r["state"] for r in rows)
    yield (
        f"Входов {len(rows)}, все части stored {states['stored']}, частично {states['partial']}, "
        f"отказы {states['refused']}, недоступно {states['unavailable']}, "
        f"повторов {sum(r['replay'] for r in rows)}"
    )
    yield "Анализ отключён. Техническое чтение без сверки с эталоном. Подробности в results.jsonl."
    yield "В первой колонке указано состояние, затем число stored / ожидаемое число частей."
    for r in rows:
        why = Counter(p["reason"] for p in r["parts"] if p["reason"])
        reasons = ", ".join(f"{reason} ×{n}" for reason, n in why.items())
        total = r["expected"] if r["expected"] is not None else "?"
        note = "повтор " if r["replay"] else ""
        if r["duplicate_of"]:
            note += "дубль "
        yield (
            f"{r['state']:11} {r['counts']['stored']}/{total} {json.dumps(r['path'], ensure_ascii=False)} "
            f"{note}{r['stage']} {r['reason'] or ''} {reasons} {r.get('details', '')}"
        ).rstrip()


def schedule(entries):
    """Offer the stable formats first. Keep their order, use remaining space for small PDFs."""

    def priority(i):
        item = entries[i]
        trial = item["signature"] == "pdf"
        return trial, item["bytes"] if trial else 0

    return sorted(range(len(entries)), key=priority)


def run_batch(root, project, out_dir, *, corpus=None, defer_pdf=False):
    root = Path(root)
    if root.is_symlink():
        raise ValueError("root symlink")
    root = root.resolve(strict=True)
    out_dir = Path(out_dir)
    if out_dir.resolve().is_relative_to(root):
        raise ValueError("output inside input")
    command = client(project)
    with opened(root, DIRECTORY) as fd:
        entries = list(inventory(fd, root, corpus))
        out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        out = Path(tempfile.mkdtemp(prefix="run-", dir=out_dir))
        print(out, flush=True)
        manifest = dict(protocol="batch/1", root=str(root), project=project, client=command[-1], entries=entries)
        (out / "inventory.json").write_text(json.dumps(manifest, indent=2))
        order = schedule(entries) if defer_pdf else range(len(entries))
        if defer_pdf:
            plan = dict(
                policy="defer-pdf/1",
                order=order,
                upper_bytes={
                    kind: sum(e["bytes"] or 0 for e in entries if (e["signature"] == "pdf") == trial)
                    for kind, trial in (("primary", False), ("pdf", True))
                },
            )
            (out / "schedule.json").write_text(json.dumps(plan))
        rows: list[dict[str, object]] = []
        completed = {}
        with (out / "results.jsonl").open("x") as results:
            for index in order:
                entry = entries[index]
                start = time.monotonic()
                row = process(fd, entry, command, out)
                row["seconds"] = round(time.monotonic() - start, 3)
                completed[index] = row
                while len(rows) in completed:
                    rows.append(completed.pop(len(rows)))
                    print(json.dumps(rows[-1]), file=results, flush=True)
                print(len(rows) + len(completed), row["state"], row["reason"] or "-", flush=True)
        report = "\n".join(summary(rows)) + "\n"
        (out / "summary.txt").write_bytes(report.encode(errors="backslashreplace"))
        print(report.splitlines()[0])
        print(out / "summary.txt")
        return 0 if rows and all(r["state"] == "stored" for r in rows) else 2


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--project", default=os.environ.get("COMPOSE_PROJECT_NAME", "unidock-local"))
    parser.add_argument("--out", type=Path, default=ROOT / "target/batch")
    parser.add_argument("--defer-pdf", action="store_true", help="offer experimental PDFs last, smallest first")
    args = parser.parse_args()
    try:
        return run_batch(args.directory, args.project, args.out, defer_pdf=args.defer_pdf)
    except ValueError as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    sys.exit(main())
