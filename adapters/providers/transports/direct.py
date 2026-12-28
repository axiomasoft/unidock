"""E08 direct CLI process transport for offline controls only. No live executable path."""

import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

from ops.scratch import Scratch

from ..protocol import encode, require, sha, strict

LIMIT = 16384


@dataclass(frozen=True)
class Settings:
    codex: bool = False
    agy: bool = False
    timeout_ms: int = 1500

    def check(self, route):
        require(route in ("codex", "agy"), "unsupported")
        require(getattr(self, route) is True, "disabled")
        require(type(self.timeout_ms) is int and 0 < self.timeout_ms <= 2000, "timeout_limit")


def read(path):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and 0 < info.st_size < LIMIT, "output_file")
    return path.read_text(encoding="utf-8")


class Direct:
    """One local child per armed call. The journal lives outside the namespace."""

    model = "integer-double"
    revision = "1"

    def mounts(self):
        return []

    def __init__(self, settings, profile, packet, journal, fault=None, *, double=None):
        settings.check(profile.route)
        require(double is not None and Path(double).is_file(), "double")
        require(
            profile.synthetic is True
            and profile.account == "synthetic"
            and profile.model == self.model
            and profile.revision == self.revision,
            "closed",
        )
        require(
            fault
            in (
                None,
                "lost",
                "timeout",
                "address",
                "identity",
                "layer",
                "range",
                "large",
                "early",
                "symlink",
                "wrong",
                "model",
                "revision",
                "retry",
                "discrepancy",
            ),
            "fault",
        )
        self.request = profile.prepare(packet, ()).prepare(profile.model, packet)
        self.settings, self.profile = settings, profile
        self.packet, self.journal, self.fault = packet, journal, fault or ""
        self.double = Path(double)

    def call(self, key, request):
        require(request == self.request, "changed")
        self.settings.check(self.profile.route)
        require(
            self.journal.execute(
                """
            INSERT INTO calls SELECT id,?,? FROM effects
            WHERE id=? AND op='call.armed' AND slot=0
        """,
                (sha(request), len(encode(request)) + len(self.packet.png), key),
            ).rowcount
            == 1,
            "not armed",
        )
        try:
            with Scratch() as folder:
                return self._run(Path(folder), request)
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError from exc
        except (OSError, subprocess.CalledProcessError) as exc:
            raise ConnectionError from exc

    def _run(self, root, request):
        src, out = root / "in", root / "out"
        src.mkdir()
        out.mkdir()
        (src / "schema.json").write_bytes(encode(request["schema"]))
        if self.packet.png:
            (src / "001.png").write_bytes(self.packet.png)
        agy = self.profile.route == "agy"
        if agy:
            (src / "task.json").write_text(request["task"], encoding="utf-8")
        # No shell, inherited credentials, project, network or host CLI installation.
        args = [
            "/usr/bin/prlimit",
            "--as=134217728",
            "--cpu=2",
            f"--fsize={LIMIT}",
            "--nofile=64",
            "--core=0",
            "--",
            "/usr/bin/bwrap",
            "--unshare-all",
            "--die-with-parent",
            "--new-session",
            "--ro-bind",
            "/usr/lib",
            "/usr/lib",
            "--ro-bind",
            "/usr/lib64",
            "/usr/lib64",
            "--symlink",
            "usr/lib",
            "/lib",
            "--symlink",
            "usr/lib64",
            "/lib64",
            "--dev",
            "/dev",
            "--tmpfs",
            "/home",
            "--ro-bind",
            "/usr/bin/python3",
            "/usr/bin/python3",
            "--ro-bind",
            str(self.double),
            "/bin/" + self.profile.route,
            "--ro-bind",
            str(src),
            "/in",
            "--bind",
            str(out),
            "/out",
            "--chdir",
            "/home",
            *self.mounts(),
            *request["argv"],
        ]
        with (root / "stdout").open("xb") as stdout, (root / "stderr").open("xb") as stderr:
            subprocess.run(  # noqa: S603
                args,
                input=request.get("stdin", "").encode(),
                stdout=stdout,
                stderr=stderr,
                check=True,
                timeout=self.settings.timeout_ms / 1000,
                env={"HOME": "/home", "PATH": "/bin", "TRIAL_FAULT": self.fault},
            )
        if self.fault == "lost":
            raise ConnectionError
        require((root / "stderr").stat().st_size == 0, "diagnostics")
        expected = {"trace.json"} if agy else {"trace.json", "result.json"}
        require({p.name for p in out.iterdir()} == expected, "outputs")
        trace = strict(read(out / "trace.json"))
        require(
            type(trace) is dict and set(trace) == {"account", "model", "revision", "physical", "image_sha", "reads"},
            "trace",
        )
        reads = [{"tool": "read_file" if agy else "stdin", "sha": sha(self.packet.instruction().encode())}]
        if self.packet.png:
            reads.append({"tool": "read_file" if agy else "--image", "sha": sha(self.packet.png)})
        require(trace.pop("reads") == reads, "scope")
        receipt = dict(**trace, usage=1, unit="launch", request_sha=sha(request), stdout=read(root / "stdout"), exit=0)
        if agy:
            event = strict(receipt["stdout"])
            require(strict(event["response"]) == event["structured_output"], "final reply")
            receipt.update(tool="read_file", range_ok=True)
        else:
            receipt.update(file=read(out / "result.json"), fresh_regular_file=True)
        return encode(receipt)
