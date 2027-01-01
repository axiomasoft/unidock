"""Measure a real host.status with a growing set of distinct held originals."""

import json
import os
import secrets
import subprocess
from pathlib import Path
from time import monotonic, monotonic_ns, sleep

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


def measure(project: str, overlay: Path) -> None:
    compose(project, "up", "-d", "--wait", "app", timeout=180, overlays=[overlay])
    app = compose(project, "ps", "-q", "app", capture_output=True, text=True).stdout.strip()

    def request(op: str) -> dict:
        try:
            return json.loads(
                docker(
                    "exec",
                    "--user",
                    "11001:33",
                    app,
                    "/unidock",
                    op,
                    "/reader.sha",
                    "sample",
                    capture_output=True,
                    text=True,
                    timeout=45,
                ).stdout
            )
        except subprocess.CalledProcessError as e:
            raise AssertionError(json.loads(e.stdout)["error"]) from e

    receipt = request("send")
    assert receipt["data"]["replica_alive"]
    previous = 1
    for count in COUNTS:
        for start in range(previous, count, 10_000):
            seed(project, start, min(start + 9_999, count - 1))
        previous = count
        assert request("status")["data"] == receipt["data"]
        samples = []
        for _ in range(SAMPLES):
            start = monotonic_ns()
            reply = request("status")
            samples.append((monotonic_ns() - start) // 1_000)
            assert reply["data"] == receipt["data"]
        samples.sort()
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
            assert scan["age_s"] is not None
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
