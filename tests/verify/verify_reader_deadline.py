"""Measure large synthetic XLSX on fresh Compose installations with and without slow writes."""

from __future__ import annotations

import io
import json
import os
import secrets
import subprocess
import time
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from ops.scratch import Scratch
from ops.volumes import compose, fresh
from tests.fixtures.ooxml import workbook

ROWS = 120_000
TIMEOUT_S = 120
# Keep this test independent of the host filesystem's existing occupancy.
# A local tmpfs volume must stay mounted across init -> app.
VOLUME = """
services:
  keep-mounted:
    image: postgres:19.0-trixie
    pull_policy: never
    network_mode: none
    user: "33:33"
    read_only: true
    cap_drop: [ALL]
    security_opt: [no-new-privileges:true]
    entrypoint: ["/bin/sleep", "360"]
    volumes: ["originals:/originals:ro"]
  init:
    depends_on:
      keep-mounted: {condition: service_started}
volumes:
  originals:
    driver: local
    driver_opts:
      type: tmpfs
      device: tmpfs
      o: "size=64m,uid=33,gid=33,mode=0700,noexec,nodev,nosuid"
"""
SLOW = """
CREATE FUNCTION fs.slow_commit() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN PERFORM pg_sleep(2); RETURN NEW; END $$;
CREATE TRIGGER slow AFTER INSERT ON fs.lib_block FOR EACH ROW
WHEN (new.n < 16) EXECUTE FUNCTION fs.slow_commit()
"""


def generate(directory: Path) -> int:
    rows = (f'<row r="{n}"><c r="A{n}"><v>{n}</v></c></row>' for n in range(1, ROWS + 1))
    path = directory / "sheet.xlsx"
    with ZipFile(io.BytesIO(workbook(rows))) as source, ZipFile(path, "x") as out:
        for name in source.namelist():
            out.writestr(ZipInfo(name), source.read(name), compress_type=ZIP_DEFLATED)
    path.chmod(0o444)
    directory.chmod(0o755)
    return path.stat().st_size


def exercise(project: str, delay: bool, overlay: Path) -> dict[str, int | str]:
    def run(*args: str) -> str:
        result = compose(
            project, *args, overlays=(overlay,), env_file=os.devnull, timeout=TIMEOUT_S, capture_output=True, text=True
        )
        return result.stdout.strip()

    def sql(statement: str) -> str:
        return run(
            "exec", "-T", "db", "psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", "fs", "-c", statement
        )

    fresh(project, overlays=(overlay,), env_file=os.devnull)
    try:
        run("up", "-d", "--wait")
        if delay:
            sql(SLOW)
        started = time.monotonic_ns()
        try:
            response = json.loads(
                run("run", "--rm", "-T", "--no-deps", "client", "send", "/input/sheet.xlsx", "timeout")
            )
        except subprocess.CalledProcessError as err:
            reason = json.loads(err.stdout)["error"] if err.stdout.startswith("{") else "client"
            raise RuntimeError(f"synthetic delivery rejected ({reason})") from err
        if response.get("status") != "ok":
            raise RuntimeError("synthetic delivery rejected")
        while True:
            state = sql("SELECT state FROM fs.lib_snapshot")
            elapsed_ms = (time.monotonic_ns() - started) // 1_000_000
            if state == "sealed":
                break
            if state not in {"", "building"} or elapsed_ms > TIMEOUT_S * 1000:
                raise RuntimeError("synthetic workbook did not seal")
            time.sleep(1)
        blocks = int(sql("SELECT count(*) FROM fs.lib_block"))
        fence = int(sql("SELECT max(fence) FROM fs.wrk_job WHERE stage='read'"))
        retries = int(sql("SELECT count(*) FROM fs.wrk_read_retry"))
        # The delayed profile may need a second lease once its wait budget
        # expires. That is progress only if the prefix survives without debt.
        if (
            not 1 <= fence <= (2 if delay else 1)
            or retries
            or blocks != (ROWS + 127) // 128
            or (delay and elapsed_ms < 32_000)
        ):
            raise RuntimeError(f"unexpected progress or retry ({blocks=}, {fence=}, {retries=})")
        return {
            "delay_ms": 32_000 if delay else 0,
            "wall_ms": elapsed_ms,
            "blocks": blocks,
            "fence": fence,
            "retries": retries,
            "state": state,
        }
    finally:
        run("down", "-v")


def main() -> None:
    for key in list(os.environ):
        if key.startswith("FS_") and key != "FS_IMAGE_TAG":
            del os.environ[key]
    with Scratch() as root:
        overlay = Path(root) / "volume.yaml"
        overlay.write_text(VOLUME, encoding="utf-8")
        path = Path(root) / "input"
        path.mkdir()
        size = generate(path)
        os.environ["FS_INPUT"] = str(path)
        for delay in (False, True):
            measurement = exercise("deadline-" + secrets.token_hex(8), delay, overlay)
            print(json.dumps({"rows": ROWS, "bytes": size, **measurement}), flush=True)


if __name__ == "__main__":
    main()
