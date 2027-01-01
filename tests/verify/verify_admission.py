"""Measure a real host.status with a growing set of distinct held originals."""

import json
import os
import secrets
from pathlib import Path
from time import monotonic, sleep

from ops.scratch import Scratch
from ops.volumes import IMAGES, compose, docker, fresh, utility

COUNTS = (1, 10_000, 40_000, 100_000)
SAMPLES = 21
SEED = """
WITH hashes AS (
    SELECT i, sha256(convert_to(i::text, 'UTF8')) AS sha
    FROM generate_series(:lo, :hi) i
), blobs AS (
    INSERT INTO fs.lib_blob(sha,bytes)
    SELECT sha, length(i::text) FROM hashes RETURNING sha
)
INSERT INTO fs.lib_replica
SELECT 'disk', 'bench-' || i, '1', sha, 'managed', now(), 'infinity', 'held'
FROM blobs JOIN hashes USING(sha);
ANALYZE fs.lib_replica;
ANALYZE fs.lib_blob;
"""


def seed(project: str, lo: int, hi: int) -> None:
    if lo > hi:
        return
    utility(
        project,
        "originals",
        "bash",
        "-ec",
        'for ((i=$1; i<=$2; i++)); do printf %s "$i" >"/store/bench-$i"; done',
        "seed",
        str(lo),
        str(hi),
        write=True,
    )
    compose(
        project,
        "exec",
        "-T",
        "db",
        "psql",
        "-XAtq",
        "-v",
        "ON_ERROR_STOP=1",
        "-v",
        f"lo={lo}",
        "-v",
        f"hi={hi}",
        "-U",
        "postgres",
        "-d",
        "fs",
        text=True,
        input=SEED,
        timeout=120,
    )


def time_client(project: str, folder: Path, receipt: dict) -> list[int]:
    """Start a fresh CLI for every request. Keep Docker startup outside the timed interval."""
    lines = docker(
        "run",
        "--rm",
        "--network",
        "none",
        "--pull=never",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        "--user=11001:33",
        "--pids-limit=32",
        "--memory=256m",
        "-e",
        "FS_LOCAL=11001:33:local",
        "-e",
        "FS_HOST=11002:33:host",
        "-v",
        project + "_ipc:/ipc:ro",
        "-v",
        str(folder / "unidock") + ":/unidock:ro",
        "-v",
        str(folder / "reader.sha") + ":/reader.sha:ro",
        "--entrypoint",
        "bash",
        IMAGES[1],
        "-ec",
        """
        for ((i=0;i<=$1;i++)); do
            start=$EPOCHREALTIME
            reply=$(/unidock status /reader.sha sample)
            end=$EPOCHREALTIME
            echo "$(( ${end/./} - ${start/./} )) $reply"
        done
        """,
        "measure",
        str(SAMPLES),
        capture_output=True,
        text=True,
        timeout=120,
    ).stdout.splitlines()
    assert len(lines) == SAMPLES + 1
    samples = []
    for line in lines:
        elapsed, reply = line.split(" ", 1)
        assert json.loads(reply)["data"] == receipt and int(elapsed) > 0
        samples.append(int(elapsed))
    return sorted(samples[1:])


def measure(project: str, overlay: Path) -> None:
    compose(project, "up", "-d", "--wait", "app", timeout=180, overlays=[overlay])
    app = compose(project, "ps", "-q", "app", capture_output=True, text=True).stdout.strip()
    for name in ("unidock", "reader.sha"):
        docker("cp", f"{app}:/{name}", str(overlay.parent / name))
    receipt = json.loads(
        docker(
            "exec",
            "--user",
            "11001:33",
            app,
            "/unidock",
            "send",
            "/reader.sha",
            "sample",
            capture_output=True,
            text=True,
        ).stdout
    )["data"]
    assert receipt["replica_alive"]
    previous = 1
    for count in COUNTS:
        for start in range(previous, count, 10_000):
            seed(project, start, min(start + 9_999, count - 1))
        previous = count
        samples = time_client(project, overlay.parent, receipt)
        print(
            json.dumps(
                {
                    "held": count,
                    "samples": SAMPLES,
                    "median_us": samples[len(samples) // 2],
                    "p95_us": samples[(95 * len(samples) - 1) // 100],
                }
            ),
            flush=True,
        )

    # No host request after this loss. The periodic worker must find it by itself.
    utility(project, "originals", "rm", "/store/bench-1", write=True)
    deadline = monotonic() + 90
    while monotonic() < deadline:
        lost = compose(
            project,
            "exec",
            "-T",
            "db",
            "psql",
            "-XAtq",
            "-U",
            "postgres",
            "-d",
            "fs",
            "-c",
            "SELECT count(*) FROM fs.lib_replica WHERE state='lost'",
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()
        if lost == "1":
            report = json.loads(
                docker("exec", app, "/unidock", "metrics", capture_output=True, text=True, timeout=30).stdout
            )
            scan = report["originals_scan"]
            if scan["missing"] != 1:
                sleep(1)
                continue
            assert scan["age_s"] is not None and scan["last_attempt_ok"]
            ready = json.loads(
                docker("exec", app, "/unidock", "ready", capture_output=True, text=True, timeout=30).stdout
            )
            assert ready["lost"] == 1 and "originals_scan" not in ready
            print(json.dumps({"background_loss": True, **scan}))
            return
        sleep(1)
    raise AssertionError("background scan did not mark the missing replica")


def main() -> None:
    if not __debug__:
        raise RuntimeError("run without -O")
    for key in ("FS_LOCAL", "FS_HOST", "FS_CLIENT_USER", "FS_RUNTIME", "FS_IMAGE_PREFIX"):
        os.environ.pop(key, None)
    project = "admission" + secrets.token_hex(8)
    with Scratch() as scratch:
        overlay = Path(scratch) / "compose.yaml"
        overlay.write_text(
            "volumes:\n  originals:\n    driver_opts:\n      type: tmpfs\n      device: tmpfs\n"
            '      o: "size=1g,uid=33,gid=33,mode=0700"\n',
            encoding="utf-8",
        )
        fresh(project, overlays=[overlay])
        try:
            compose(project, "create", "app", overlays=[overlay], timeout=30)
            cid = docker(
                "run",
                "-d",
                "--rm",
                "--network",
                "none",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges:true",
                "--read-only",
                "--pull=never",
                "--user=33:33",
                "-v",
                project + "_originals:/store:ro",
                "--entrypoint",
                "sleep",
                IMAGES[1],
                "600",
                capture_output=True,
                text=True,
            ).stdout.strip()
            try:
                measure(project, overlay)
            finally:
                docker("stop", "-t", "1", cid)
        finally:
            compose(project, "down", "-v", timeout=120, overlays=[overlay])


if __name__ == "__main__":
    main()
