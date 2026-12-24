"""Operator-only read barrier shared by disposable D18 trials."""

from contextlib import contextmanager
import subprocess

from benchmarks.corpus import check
from ops.volumes import IMAGES


@contextmanager
def barrier(project):
    # The same inode as Policy::revoke. Only this disposable supervisor
    # can hold a shared lock over the gap between CLI read and physical send.
    cmd = ["docker", "run", "--rm", "-i", "--network", "none", "--pull=never",
           "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
           "--user", "34:33", "-v", project+"_authority:/store:ro", "--entrypoint",
           "flock", IMAGES[1], "-s", "-w", "4", "/store/denials",
           "sh", "-ec", "echo locked; read -r done"]
    with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as lock:
        try:
            check(lock.stdout.readline() == b"locked\n", "no lock")
            yield lock
        finally:
            lock.communicate(b"done\n", timeout=10)
            check(lock.returncode == 0, "barrier lost")
