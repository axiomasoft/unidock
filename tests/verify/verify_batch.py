"""Fresh standalone installation, interrupted client, refusal, replay and revocation."""

import json
import os
import subprocess
import sys
from pathlib import Path

from adapters.host.client import LOCAL, read
from benchmarks.corpus import check, prepare
from benchmarks.corpus.run import PROJECT, app, output, sql
from ops.scratch import Scratch
from ops.volumes import compose, fresh


def rows(folder):
    return [json.loads(line) for line in (folder / "results.jsonl").read_bytes().splitlines()]


def scenario(source):
    inputs = prepare() / "common"
    book = (inputs / "MIX-XLSX-001.xlsx").read_bytes()
    (source / "01.xlsx").write_bytes(book)
    (source / "02.bin").write_bytes((inputs / "UNKNOWN-BIN-001.bin").read_bytes())
    (source / "03.zip").write_bytes((inputs / "ARC-ZIP-002.zip").read_bytes())
    (source / "04.zip").write_bytes((inputs / "ARC-ZIP-001.zip").read_bytes())
    (source / "05.xlsx").write_bytes(b"x" * ((12 << 20) + 1))
    (source / "06.link").symlink_to(inputs)
    os.mkfifo(source / "07.pipe")
    (source / "08").mkdir()
    (source / "08/copy.bin").write_bytes(book)
    args = [
        sys.executable,
        "-Bum",
        "ops.batch",
        "--project",
        PROJECT,
        "--directory",
        source,
        "--out",
        source.parent / "results",
    ]

    def run():
        proc = subprocess.run(args, capture_output=True, text=True, timeout=100)  # noqa: S603
        check(proc.returncode == 2, proc.stderr)
        path = Path(proc.stdout.splitlines()[0])
        print(path)
        check((path / "summary.txt").exists() and path.stat().st_mode & 0o077 == 0, "private report")
        return rows(path)

    fresh(PROJECT)
    try:
        output("up", "-d", "--wait")
        with subprocess.Popen(args, stdout=subprocess.PIPE, text=True) as proc:  # noqa: S603
            interrupted = Path(proc.stdout.readline().strip())
            check(proc.stdout.readline().startswith("1 stored"), "no first result")
            proc.terminate()
            proc.wait(timeout=10)
        (first,) = rows(interrupted)
        recovered = run()
        check(
            len(recovered) == 8
            and recovered[0]["receipt"] == first["receipt"]
            and recovered[0]["replay"]
            and not recovered[-1]["replay"],
            "resume",
        )
        check(
            [r["reason"] for r in recovered[1:-1]]
            == ["unsupported", "ambiguous", "requires_expansion", "Limit", "symlink", "special_file"],
            "incorrect failure or missing input",
        )
        a, b = recovered[0], recovered[-1]
        check(
            a["sha"] == b["sha"]
            and b["duplicate_of"] == a["id"]
            and a["id"] != b["id"]
            and a["receipt"]["rev"] != b["receipt"]["rev"]
            and b["format"] == "xlsx",
            "duplicate",
        )
        check(all(not r.get("details") and r["expected"] is None for r in recovered[1:-1]), "leak")
        again = run()
        for x, y in zip(recovered, again, strict=True):
            check(
                all(x[k] == y[k] for k in x if k not in ("seconds", "replay")) and y["replay"] == bool(x["receipt"]),
                "unstable replay",
            )
        check(
            sql("SELECT count(*) FROM lib_acquisition") == sql("SELECT count(*) FROM lib_revision") == "2",
            "second write",
        )
        output("exec", "-T", "policy", "/unidock", "revoke", f"local/document/{a['id']}/1")
        app("reconcile")
        denied = run()
        check(
            denied[0]["reason"] == "Denied"
            and not denied[0].get("details")
            and not denied[0]["receipt"]
            and denied[-1]["state"] == "stored",
            "denied occurrence",
        )
        read(LOCAL, a["receipt"], {"page": {"limit": 1}}, error="Denied")
        print("PASS", PROJECT, "resume, 8 inputs, two acquisitions, two revisions, isolated denial")
    finally:
        compose(PROJECT, "down", "-v")


if __name__ == "__main__":
    os.umask(0o077)
    for name in ("FS_LOCAL", "FS_HOST", "FS_CLIENT_USER", "FS_RUNTIME"):
        os.environ.pop(name, None)
    with Scratch() as root:
        source = Path(root) / "inputs"
        source.mkdir()
        scenario(source)
