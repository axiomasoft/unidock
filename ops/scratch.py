"""Private per-run workspace. Only stale, marked directories here may be swept."""

import argparse
import fcntl
import os
import re
import shutil
import stat
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path

BASE = Path(__file__).resolve().parents[1] / "tmp"
MARK = ".unidock-scratch-v1"


@contextmanager
def locked_root():
    BASE.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(BASE, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise PermissionError(f"expected private directory (0700): {BASE}")
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


class Scratch:
    """TemporaryDirectory interface. The application's directory starts empty."""

    def __init__(self):
        with locked_root():
            self.path = Path(tempfile.mkdtemp(prefix="fs-", dir=BASE))
            self.fd: int | None = os.open(self.path, os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX)
                (self.path / MARK).write_text(self.path.name)
                (self.path / "work").mkdir(mode=0o700)
                self.name = str(self.path / "work")
            except BaseException:
                os.close(self.fd)
                shutil.rmtree(self.path)
                raise

    def cleanup(self):
        if self.fd is not None:
            try:
                with locked_root():
                    if not os.path.samestat(self.path.lstat(), os.fstat(self.fd)):
                        raise ValueError("workspace replaced")
                    shutil.rmtree(self.path)
            finally:
                os.close(self.fd)
                self.fd = None

    def __enter__(self):
        return self.name

    def __exit__(self, *_):
        self.cleanup()


def inspect(path, clean):
    info = path.lstat()
    if not (
        re.fullmatch(r"fs-[a-z0-9_]{8}", path.name)
        and stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.getuid()
        and stat.S_IMODE(info.st_mode) == 0o700
    ):
        return "unmanaged"
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "active"
        marker = path / MARK
        if not (
            marker.is_file()
            and not marker.is_symlink()
            and marker.stat().st_size == len(path.name)
            and marker.read_bytes() == path.name.encode()
            and os.path.samestat(path.lstat(), os.fstat(fd))
        ):
            return "unmanaged"
        if not clean:
            return "stale"
        shutil.rmtree(path)
        return "removed"
    finally:
        os.close(fd)


def audit(clean=False):
    with locked_root():
        return {p.name: inspect(p, clean) for p in sorted(BASE.iterdir())}


def run(command):
    work = Scratch()
    with work as folder:
        env = dict(os.environ, TMPDIR=folder, TMP=folder, TEMP=folder, GIT_CEILING_DIRECTORIES=folder)
        if work.fd is None:
            raise RuntimeError("scratch workspace descriptor is closed")
        return subprocess.run(command, env=env, pass_fds=(work.fd,)).returncode  # noqa: S603


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("status", "clean", "run"))
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if args.action == "run":
        if not args.command:
            parser.error("run requires a command")
        raise SystemExit(run(args.command))
    if args.command:
        parser.error("unexpected arguments")
    states = audit(args.action == "clean")
    for name, state in states.items():
        print(state, name)
    if not states:
        print("clean", BASE)
    raise SystemExit(int(any(s in ("stale", "unmanaged") for s in states.values())))
