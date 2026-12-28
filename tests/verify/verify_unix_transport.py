"""Live Docker Compose verification for UnixSocketTransport <-> /unidock serve and atomic revoke."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

from adapters.host import HostClient
from adapters.host.sdk.unix_transport import MAX_INGEST_BYTES
from benchmarks.corpus import RUNS, check, private
from benchmarks.corpus.fixture import fixture
from ops.scratch import Scratch
from ops.volumes import ROOT, compose, digest, fresh


def _project_name() -> str:
    return "fsunix" + os.urandom(4).hex()


def _compose(
    project: str,
    *args: str,
    fail: bool = False,
    compose_file: str = "deploy/compose.yaml",
    overlay: Path | None = None,
) -> str:
    cmd = ["docker", "compose", "-p", project, "-f", str(ROOT / compose_file)]
    if overlay is not None and compose_file == "deploy/compose.yaml":
        cmd.extend(["-f", str(overlay)])
    cmd.extend(args)
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=120)  # noqa: S603
    if bool(res.returncode) != fail:
        raise RuntimeError(f"{project} {args} rc={res.returncode}\nstdout={res.stdout}\nstderr={res.stderr}")
    return res.stdout.strip() or res.stderr.strip()


def _wait_ready(client: HostClient, receipt: dict) -> dict:
    for _ in range(100):
        page = client.read_page(receipt, limit=16)
        if page["state"] == "page":
            return page
        check(page == {"state": "pending"}, f"unexpected state: {page}")
        time.sleep(0.1)
    raise TimeoutError("snapshot pending timeout")


def exercise(tmp_root: Path) -> None:
    project = _project_name()
    host_project = project + "host"
    fresh(project)
    fresh(host_project)
    env_backup = os.environ.copy()
    for key in ("FS_LOCAL", "FS_HOST", "FS_CLIENT_USER", "FS_SENDER_USER", "FS_RUNTIME"):
        os.environ.pop(key, None)
    input_dir = tmp_root / "input"
    input_dir.mkdir(mode=0o755)
    fixture(input_dir)
    # Disposable tmpfs /originals overlay so LoadShedder measures an isolated empty FS
    # instead of the host's root filesystem utilization. A minimal pin service keeps
    # the tmpfs volume mounted between init exiting and app starting.
    overlay = tmp_root / "tmpfs-originals.yaml"
    overlay.write_text(
        "services:\n"
        "  originals-pin:\n"
        "    image: unidock/database:current\n"
        "    pull_policy: never\n"
        "    network_mode: none\n"
        "    read_only: true\n"
        "    cap_drop: [ALL]\n"
        "    security_opt: [no-new-privileges:true]\n"
        "    mem_limit: 32m\n"
        "    pids_limit: 4\n"
        "    entrypoint: [sleep, infinity]\n"
        "    volumes:\n"
        "      - originals:/originals:ro\n"
        "volumes:\n"
        "  originals:\n"
        "    driver: local\n"
        "    driver_opts:\n"
        "      type: tmpfs\n"
        "      device: tmpfs\n"
        "      o: size=64m,uid=33,gid=33,mode=0700\n",
        encoding="utf-8",
    )
    origin = [{"kind": "document", "id": "17", "version": "51", "ordinal": 3, "inventory": "list-8"}]
    os.environ["FS_PROJECT"] = project
    os.environ["FS_INPUT"] = str(input_dir)
    os.environ["FS_ALLOWED_PATHS"] = json.dumps([{"occurrence": "slot-A", "origin": origin}])
    try:
        _compose(project, "up", "-d", "--wait", "--wait-timeout", "60", overlay=overlay)
        ipc_vol = f"{project}_ipc"
        check(MAX_INGEST_BYTES == (12 << 20), "unexpected MAX_INGEST_BYTES")

        # Run real UnixSocketTransport directly inside a read-only container mounting :ro /ipc.
        probe_script = r"""
import json, os, sys
from pathlib import Path
from adapters.host import AllowAllPolicyHook, HostClient, SourceDeniedError
from adapters.host.sdk.errors import SchemaError, TransportLostError
from adapters.host.sdk.unix_transport import MAX_INGEST_BYTES, UnixSocketTransport

assert MAX_INGEST_BYTES == (12 << 20)
t = UnixSocketTransport("/ipc/library.sock", source="host", timeout_s=20.0)
c = HostClient(t, policy=AllowAllPolicyHook())
book = Path("/input/book.xlsx").read_bytes()
origin = [{"kind": "document", "id": "17", "version": "51", "ordinal": 3, "inventory": "list-8"}]
m1, d1 = c.builder.build_archive_entry(
    book, object_key="u_arch", version_key="1", occurrence="slot-A", origin=origin, delivery_key="u_arch"
)
r1 = c.ingest(m1, d1)
assert r1["state"] == "accepted", r1

# Oversize > 12 MiB rejected cleanly with Limit.
big = b"a" * ((12 << 20) + 1)
m_big, _ = c.builder.build_archive_entry(
    big, object_key="u_big", version_key="1", occurrence="slot-A", origin=origin, delivery_key="u_big"
)
res_big = t.ingest(m_big, big)
assert res_big["status"] == "error" and res_big["error"] == "Limit", res_big

# Mismatched 16 MiB handshake rejected by Rust serve().
try:
    UnixSocketTransport("/ipc/library.sock", source="host", max_bytes=(16 << 20)).status(m1)
    raise AssertionError("expected SchemaError for 16 MiB handshake")
except (SchemaError, TransportLostError):
    pass
print(json.dumps(r1))
"""
        run_cmd = [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--user",
            "11002:33",
            "--group-add",
            "33",
            "-v",
            f"{ipc_vol}:/ipc:ro",
            "-v",
            f"{input_dir}:/input:ro",
            "-v",
            f"{ROOT / 'adapters'}:/opt/unidock/adapters:ro",
            "-v",
            f"{ROOT / 'schemas'}:/opt/unidock/schemas:ro",
            "-e",
            "PYTHONPATH=/opt/unidock",
            "-e",
            "PYTHONDONTWRITEBYTECODE=1",
            "python:3.12-slim",
            "python3",
            "-B",
            "-c",
            probe_script,
        ]
        docker_bin = shutil.which("docker")
        if docker_bin is None:
            raise FileNotFoundError("docker executable not found on PATH")
        probe_image = None
        for candidate in ("unidock/bridge:current", "python:3.12-slim"):
            if subprocess.run([docker_bin, "image", "inspect", candidate], capture_output=True).returncode == 0:  # noqa: S603
                probe_image = candidate
                break
        if probe_image is not None:
            run_cmd[run_cmd.index("python:3.12-slim")] = probe_image
            out = subprocess.run(run_cmd, capture_output=True, text=True, timeout=60, check=True)  # noqa: S603
            receipt_host = json.loads(out.stdout.strip())
            print(f"PASS verify_unix_transport ({probe_image})", receipt_host["rev"])
        else:
            print("SKIP container probe: neither unidock/bridge:current nor python:3.12-slim is available locally")

        # Verify atomic revoke in app container keeps unrelated local doc available immediately
        # and denies the revoked archive doc without requiring a separate reconcile command.
        book_path = input_dir / "book.xlsx"
        host_manifest = {
            "v": 1,
            "delivery_key": "u_host_rev",
            "external": {"kind": "document", "object_key": "obj_rev", "version_key": "1", "occurrence": "slot-A"},
            "version_no": 1,
            "origin": origin,
            "acl": "acl",
            "bytes": book_path.stat().st_size,
            "sha": digest(book_path),
        }
        host_json = input_dir / "host.json"
        host_json.write_text(json.dumps(host_manifest), encoding="utf-8")
        host_json.chmod(0o444)
        host_accepted = json.loads(
            _compose(
                host_project,
                "run",
                "--rm",
                "--no-deps",
                "sender",
                "send",
                "/input/book.xlsx",
                "@/input/host.json",
                compose_file="deploy/host.yaml",
            )
        )["data"]
        check(host_accepted["state"] == "accepted", f"unexpected host ingest: {host_accepted}")

        local_raw = _compose(project, "run", "--rm", "--no-deps", "client", "send", "/input/book.xlsx", "k_keep")
        local_r = json.loads(local_raw)["data"]
        rev_out = json.loads(_compose(project, "exec", "-T", "app", "/unidock", "revoke", "host/document/17/51"))
        check(rev_out["epoch"] == 2 and rev_out["reconciled"] is True, f"unexpected revoke reply: {rev_out}")
        ready_after = json.loads(_compose(project, "exec", "-T", "app", "/unidock", "ready"))
        check(ready_after["epoch"] == 2, f"unexpected ready epoch: {ready_after}")
        denied_out = json.loads(
            _compose(
                host_project,
                "run",
                "--rm",
                "--no-deps",
                "sender",
                "status",
                "/input/book.xlsx",
                "@/input/host.json",
                fail=True,
                compose_file="deploy/host.yaml",
            )
        )
        check(denied_out["error"] == "Denied", f"expected Denied after atomic revoke: {denied_out}")
        snap = json.loads(_compose(project, "exec", "-T", "app", "/unidock", "snapshot", local_r["rev"]))
        check(snap["rev"] == local_r["rev"], "unrelated document unavailable after atomic revoke")
        after_raw = _compose(project, "run", "--rm", "--no-deps", "client", "send", "/input/book.xlsx", "k_after")
        check(json.loads(after_raw)["data"]["state"] == "accepted", f"new ingest failed after revoke: {after_raw}")
        print("PASS verify_unix_transport atomic_revoke", json.dumps(rev_out))
    finally:
        compose(host_project, "down", "-v")
        docker_bin = shutil.which("docker")
        if docker_bin is None:
            raise FileNotFoundError("docker executable not found on PATH")
        subprocess.run(  # noqa: S603
            [
                docker_bin,
                "compose",
                "-p",
                project,
                "-f",
                str(ROOT / "deploy/compose.yaml"),
                "-f",
                str(overlay),
                "down",
                "-v",
                "--remove-orphans",
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        os.environ.clear()
        os.environ.update(env_backup)


if __name__ == "__main__":
    private(RUNS)
    with Scratch() as tmp:
        exercise(Path(tmp))
