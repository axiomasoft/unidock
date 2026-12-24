"""Deliver a local directory or the authenticated development corpus via D18."""
import argparse
from collections import Counter
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ops.volumes import ROOT, IMAGES, docker
from adapters.batch.inventory import DIRECTORY, inventory, opened
from adapters.batch.client import process


def client(project):
    if not re.fullmatch("[a-z0-9][a-z0-9_-]*", project):
        raise ValueError("invalid project")
    volume = project + "_ipc"
    docker("volume", "inspect", volume, stdout=-1)
    image = docker("image", "inspect", "--format", "{{.Id}}", IMAGES[0], stdout=-1, text=True).stdout.strip()
    local = os.environ.get("FS_LOCAL", "11001:33:local")
    return ["docker", "run", "--rm", "-i", "--pull=never", "--network=none", "--log-driver=none",
            "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges", "--memory=512m",
            "--user", local.rsplit(":", 1)[0], "-e", "FS_LOCAL=" + local,
            "-e", "FS_HOST=" + os.environ.get("FS_HOST", "11002:33:host"), "-v", volume + ":/ipc:ro", image]


def summary(rows):
    states = Counter(r["state"] for r in rows)
    yield (f'Входов {len(rows)}, все части stored {states["stored"]}, частично {states["partial"]}, '
           f'отказы {states["refused"]}, недоступно {states["unavailable"]}, '
           f'повторов {sum(r["replay"] for r in rows)}')
    yield "Анализ отключён. Техническое чтение без сверки с эталоном. Подробности в results.jsonl."
    yield "В первой колонке указано состояние, затем число stored / ожидаемое число частей."
    for r in rows:
        why = Counter(p["reason"] for p in r["parts"] if p["reason"])
        reasons = ", ".join(f"{reason} ×{n}" for reason, n in why.items())
        total = r["expected"] if r["expected"] is not None else "?"
        note = "повтор " if r["replay"] else ""
        if r["duplicate_of"]:
            note += "дубль "
        yield (f'{r["state"]:11} {r["counts"]["stored"]}/{total} {json.dumps(r["path"], ensure_ascii=False)} '
               f'{note}{r["stage"]} {r["reason"] or ""} {reasons} {r.get("details", "")}').rstrip()


def schedule(entries):
    """Offer the stable formats first. Keep their order, use remaining space for small PDFs."""
    def priority(i):
        item = entries[i]
        trial = item["signature"] == "pdf"
        return trial, item["bytes"] if trial else 0
    return sorted(range(len(entries)), key=priority)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--directory", type=Path)
    source.add_argument("--corpus", action="store_true")
    parser.add_argument("--project", default=os.environ.get("COMPOSE_PROJECT_NAME", "fasynthes-local"))
    parser.add_argument("--out", type=Path, default=ROOT / "target/batch")
    parser.add_argument("--defer-pdf", action="store_true",
                        help="offer experimental PDFs last, smallest first")
    args = parser.parse_args()
    root = args.directory
    corpus = None
    if args.corpus:
        from benchmarks.corpus import ARCHIVE, documents, prepare, scan
        index, _ = scan(ARCHIVE, True)
        root = prepare()
        corpus = {r["file"]: r for r in documents(index)}
    if root.is_symlink():
        parser.error("root symlink")
    root = root.resolve(strict=True)
    if args.out.resolve().is_relative_to(root):
        parser.error("output inside input")
    command = client(args.project)
    with opened(root, DIRECTORY) as fd:
        entries = list(inventory(fd, root, corpus))
        args.out.mkdir(mode=0o700, parents=True, exist_ok=True)
        out = Path(tempfile.mkdtemp(prefix="run-", dir=args.out))
        print(out, flush=True)
        manifest = dict(protocol="batch/1", root=str(root), project=args.project, client=command[-1], entries=entries)
        (out/"inventory.json").write_text(json.dumps(manifest, indent=2))
        order = schedule(entries) if args.defer_pdf else range(len(entries))
        if args.defer_pdf:
            plan = dict(policy="defer-pdf/1", order=order, upper_bytes={
                kind: sum(e["bytes"] or 0 for e in entries if (e["signature"] == "pdf") == trial)
                for kind, trial in (("primary", False), ("pdf", True))})
            (out/"schedule.json").write_text(json.dumps(plan))
        rows = []
        completed = {}
        with (out/"results.jsonl").open("x") as results:
            for index in order:
                entry = entries[index]
                start = time.monotonic()
                row = process(fd, entry, command, out)
                row["seconds"] = round(time.monotonic()-start, 3)
                completed[index] = row
                while len(rows) in completed:
                    rows.append(completed.pop(len(rows)))
                    print(json.dumps(rows[-1]), file=results, flush=True)
                print(len(rows)+len(completed), row["state"], row["reason"] or "-", flush=True)
        report = "\n".join(summary(rows)) + "\n"
        (out/"summary.txt").write_bytes(report.encode(errors="backslashreplace"))
        print(report.splitlines()[0])
        print(out / "summary.txt")
        return 0 if rows and all(r["state"] == "stored" for r in rows) else 2


if __name__ == "__main__":
    sys.exit(main())
