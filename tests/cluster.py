"""Common socket guard for disposable PostgreSQL tests."""
import os
from pathlib import Path
from ops.scratch import BASE, MARK


def isolated(socket):
    work = Path(os.environ["TMPDIR"])
    owner = work.parent
    return (owner.parent == BASE and work.name == "work" and work.resolve() == work
            and (owner / MARK).read_text() == owner.name and socket.resolve() == socket
            and socket.parent.parent == work and socket.parent.name.startswith("fs-")
            and socket.name == "ipc")
