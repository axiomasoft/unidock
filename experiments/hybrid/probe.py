"""Read only local versions/help in separate namespaces. No model or login commands."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import stat
import subprocess

from adapters.providers.protocol import CHANNELS, Packet
from adapters.wire import require, sha


def run(executable, route, *, help_only):
    flags = ["--version"]
    if help_only:
        flags = ["exec", "--help"] if route == "codex" else ["--help"]
    # No project, shell, login profile, credentials, application socket or network.
    command = [
        "/usr/bin/prlimit", "--cpu=3", "--core=0", "--fsize=65536", "--nofile=64",
        "--", "/usr/bin/bwrap", "--unshare-all", "--die-with-parent", "--new-session",
        "--clearenv", "--setenv", "HOME", "/home", "--setenv", "PATH", "/bin",
        "--ro-bind", "/usr/lib", "/usr/lib", "--ro-bind", "/usr/lib64", "/usr/lib64",
        "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
        "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/home", "--tmpfs", "/tmp",
        "--ro-bind", executable, "/bin/"+route, "--chdir", "/home", "/bin/"+route, *flags,
    ]
    reply = subprocess.run(command, env={}, stdin=subprocess.DEVNULL, capture_output=True,
                           timeout=6, check=True)
    if help_only and route == "agy" and not reply.stdout and reply.stderr.startswith(b"Usage of agy:"):
        require(len(reply.stderr) <= 65536, "diagnostics")
        return reply.stderr
    require(not reply.stderr and 0 < len(reply.stdout) <= 65536, "diagnostics")
    return reply.stdout


def inspect(route):
    require(route in ("codex", "agy"), "route")
    path = shutil.which(route)
    if not path:
        return dict(status="missing")
    try:
        executable = Path(path).resolve(strict=True)
        before = executable.stat()
        require(stat.S_ISREG(before.st_mode), "file")
        with executable.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        version = run(executable, route, help_only=False).decode().strip()
        require(re.fullmatch(r"(?:codex-cli )?[0-9]+\.[0-9]+\.[0-9]+", version), "version")
        usage = run(executable, route, help_only=True)
        after = executable.stat()
        require(before == after and before.st_ctime_ns == after.st_ctime_ns, "changed")
    except (OSError, ValueError, subprocess.SubprocessError):
        return dict(status="probe_failed")
    # Inspect the actual argv template without ever sending it to the executable.
    request = CHANNELS[route].prepare("unassigned", Packet(("t",), (), "", png=b"x"))
    options = sorted(a for a in request["argv"] if a.startswith("-") and a != "-")
    advertised = set(re.findall(r"^\s*(?:-\w,\s+)?(-{1,2}[a-z0-9-]+)\s", usage.decode(), re.M))
    advertised.update(re.findall(r"^\s*(-\w), ", usage.decode(), re.M))
    return dict(status="help_only", version=version, executable_sha256=digest,
                help_sha256=sha(usage), options=options, missing_options=sorted(set(options)-advertised),
                image_flag="--image" in advertised, model_identity=None, token_quota=None,
                transport_verified=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", action="store_true")
    parser.add_argument("--agy", action="store_true")
    args = parser.parse_args()
    report = dict(mode="isolated_help", external_calls=0)
    for route in ("codex", "agy"):
        report[route] = inspect(route) if getattr(args, route) else dict(status="disabled")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
