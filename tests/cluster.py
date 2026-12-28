"""Common socket guard for disposable PostgreSQL tests."""

import os
from pathlib import Path

from ops.scratch import BASE, MARK


def isolated(socket):
    work = Path(os.environ["TMPDIR"])
    owner = work.parent
    host_env = os.environ.get("FS_SOCKET_HOST")
    if host_env:
        host_socket = Path(host_env)
        if not os.path.samefile(socket, host_socket):
            return False
        target = host_socket
    else:
        target = socket
    return (
        owner.parent == BASE
        and work.name == "work"
        and work.resolve() == work
        and (owner / MARK).read_text() == owner.name
        and target.resolve() == target
        and target.parent.parent == work
        and target.parent.name.startswith("fs-")
        and target.name == "ipc"
    )
