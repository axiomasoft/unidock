"""Host-read D18 client helper shared by tests and offline benchmarks."""

import json
import shutil
import subprocess

import jsonschema

from adapters.wire import encode, require
from ops.volumes import IMAGES, ROOT

LOCAL, HOST = "11001:33", "11002:33"
WIRE = jsonschema.Draft202012Validator(json.loads((ROOT / "schemas/host/v1/host-read.json").read_bytes()))
ADDRESS = jsonschema.Draft202012Validator(json.loads((ROOT / "schemas/v1/address.json").read_bytes()))


def read(user, receipt, query, *, error=None, lose=False, change=None, project="unidock-local"):
    request = dict(v=1, op="host.read", id="read", payload=dict(receipt=receipt, query=query))
    raw = encode(request)
    if change:
        raw = change(raw)
    if error != "BadSchema":
        WIRE.validate(request)
    docker = shutil.which("docker")
    if docker is None:
        raise RuntimeError("docker_unavailable")
    proc = subprocess.run(  # noqa: S603
        [
            docker,
            "run",
            "--rm",
            "-i",
            "--network",
            "none",
            "--pull=never",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--user",
            user,
            "-v",
            project + "_ipc:/ipc:ro",
            IMAGES[0],
            "lose-read" if lose else "host-read",
        ],
        input=raw,
        capture_output=True,
        timeout=45,
    )
    if error is None and proc.returncode != 0:
        if not proc.stdout:
            raise ValueError("authority_unavailable")
        denied = json.loads(proc.stdout)
        WIRE.validate(denied)
        if proc.returncode == 2 and denied["error"] == "Denied" and denied["data"] is None:
            raise ValueError("source_denied")
    if error == "offline":
        require(proc.returncode != 0 and not proc.stdout, "data during lag")
        return
    require(proc.returncode == (2 if error else 0), f"client exit {proc.returncode} {proc.stderr[:80]!r}")
    reply = json.loads(proc.stdout)
    if lose:
        require(reply == {"state": "unknown"}, "no lost read")
        return
    WIRE.validate(reply)
    require(reply["error"] == error and (reply["data"] is None) == bool(error), "unexpected disclosure")
    if not error:
        require(reply["id"] == "read", "correlation")
    return reply["data"]


def page(after=None, limit=128):
    return {"page": dict(after=after, limit=limit)}
