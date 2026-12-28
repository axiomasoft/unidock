"""Synthetic provider profiles, authorization stub, and isolated CLI double runner."""

import hmac
import secrets
import shutil
import struct
import subprocess
import tempfile
import time
import zlib
from contextlib import contextmanager
from pathlib import Path

from adapters.providers.attempt import Profile
from adapters.providers.protocol import Hub, encode, sha


def marker(n):
    def chunk(name, data):
        return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(bytes([0, n, 0, 0])))
        + chunk(b"IEND", b"")
    )


def profile(name):
    return Profile(
        name,
        "trial-" + name.removeprefix("hub-"),
        "synthetic",
        "1",
        True,
        frozenset({"text", "pixels"}),
        frozenset(Hub.checks),
        int(time.time()) + 600,
        synthetic=True,
    )


class Authority:
    data = spend = live = True
    epoch = 1
    budget = 1000000
    fail = None

    def __init__(self, key):
        self.key = key

    def bind(self, p, packet, uploads):
        public = dict(route=p.route, model=p.model, account=p.account, revision=p.revision)
        self.scope = dict(
            space="trial",
            source="demo",
            actor="operator",
            purpose="transport",
            paths=[["rev", "inventory", "ancestor"]],
            watermark="w1",
            layers=sorted(p.layers),
            bundle=sha(
                [
                    public,
                    packet.instruction(),
                    sha(packet.png),
                    sha(packet.pdf),
                    list(map(sha, uploads)),
                ]
            ),
        )

    @contextmanager
    def section(self, request):
        token = dict(request=request, nonce=secrets.token_hex(16), expires=time.time() + 3)
        if self.fail == "expired":
            token["expires"] -= 6
        signature = hmac.digest(self.key, encode(token), "sha256")
        if self.fail == request["action"]:
            signature = b"invalid"
        if self.fail == "lost_arm" and request["action"] == "call.armed":
            self.live = False
        yield token, signature


def cli(request, png, work):
    with tempfile.TemporaryDirectory(dir=work) as folder:
        root = Path(folder)
        src, out = root / "input", root / "output"
        src.mkdir()
        out.mkdir()
        (src / "001.png").write_bytes(png)
        (src / "schema.json").write_bytes(encode(request["schema"]))
        if "task" in request:
            (src / "task.json").write_text(request["task"])
        bwrap_bin = shutil.which("bwrap")
        if bwrap_bin is None:
            raise FileNotFoundError("bwrap executable not found on PATH")
        result = subprocess.run(  # noqa: S603
            [
                bwrap_bin,
                "--unshare-all",
                "--die-with-parent",
                "--new-session",
                "--ro-bind",
                "/usr",
                "/usr",
                "--symlink",
                "usr/lib",
                "lib",
                "--symlink",
                "usr/lib64",
                "lib64",
                "--dev",
                "/dev",
                "--proc",
                "/proc",
                "--tmpfs",
                "/home",
                "--ro-bind",
                src,
                "/in",
                "--bind",
                out,
                "/out",
                "--ro-bind",
                Path(__file__).with_name("cli_double.py"),
                "/mock.py",
                "--chdir",
                "/home",
                "/usr/bin/python3",
                "-I",
                "-B",
                "/mock.py",
                *request["argv"],
            ],
            input=request.get("stdin", ""),
            text=True,
            capture_output=True,
            timeout=4,
            env={"HOME": "/home", "PATH": "/usr/bin"},
            check=True,
        )
        path = out / "result.json"
        return dict(
            stdout=result.stdout,
            file=path.read_text() if path.exists() else None,
            fresh_regular_file=path.is_file() and not path.is_symlink(),
            exit=result.returncode,
            tool="read_file",
            range_ok=True,
        )
