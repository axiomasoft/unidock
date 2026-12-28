"""Private PostgreSQL 19 sockets. There is deliberately no DSN or production mode."""

import os
import re
import subprocess
from pathlib import Path

from adapters.wire import require
from tests.cluster import isolated


class Cluster:
    def __init__(self):
        cid = os.environ["FS_PITR_CID"]
        require(re.fullmatch("[a-f0-9]{64}", cid), "container")
        socket = Path(os.environ["FS_SOCKET"]).resolve()
        require(
            isolated(socket),
            "lab only",
        )
        self.command = ["docker", "exec", "-i", cid]
        require(
            self.sql(
                "SELECT current_setting('archive_mode')='on' AND NOT EXISTS(TABLE fs.lib_gate)",
                db="fs",
            )
            == "t",
            "fresh cluster",
        )

    def execute(self, *args, body=None):
        return subprocess.run(  # noqa: S603
            [*self.command, *args],
            input=body,
            text=True,
            stdout=subprocess.PIPE,
            check=True,
            timeout=100,
        ).stdout.strip()

    def sql(self, statement, db="postgres", node="ipc"):
        return self.execute(
            "psql",
            "-XAtq",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            "postgres",
            "-h",
            "/" + node,
            "-d",
            db,
            body=statement,
        )

    def backup(self):
        self.execute(
            "sh",
            "-ec",
            """
          pg_basebackup -U postgres -h /ipc -D /tmp/base -X stream -c fast
          pg_verifybackup /tmp/base
        """,
        )

    def seal(self):
        segment = self.sql(
            "SELECT pg_walfile_name(pg_create_restore_point('after_denial'));SELECT pg_switch_wal()"
        ).splitlines()[0]
        require(re.fullmatch("[0-9A-F]{24}", segment), "segment")
        self.execute(
            "sh",
            "-ec",
            f"""until test -e /tmp/p04/pg_wal/archive_status/{segment}.done; do sleep .1; done""",
        )
        return [
            int(line.split()[0])
            for line in self.execute("du", "-sb", "/tmp/base", "/tmp/wal").splitlines()  # noqa: S108  # docker container path
        ]

    def restore(self, name):
        require(name in ("before_denial", "after_denial"), "point")
        root = "/tmp/" + name  # noqa: S108  # docker container path
        socket = "/ipc/new" if name == "after_denial" else root
        self.execute(
            "sh",
            "-ec",
            f"""
          mkdir -p {root} {socket}
          cp -a /tmp/base {root}/data
          touch {root}/data/recovery.signal
          cat >>{root}/data/postgresql.auto.conf <<EOF
restore_command='cp /tmp/wal/%f %p'
recovery_target_name='{name}'
recovery_target_action='promote'
archive_mode=off
listen_addresses=''
unix_socket_directories='{socket}'
unix_socket_permissions=0700
EOF
          pg_ctl -D {root}/data -l {root}/log -w start || {{ cat {root}/log >&2; exit 1; }}
          until test "$(psql -XAtq -h {socket} -U postgres -c 'SELECT pg_is_in_recovery()')" = f; do
            test -f {root}/data/postmaster.pid || {{ cat {root}/log >&2; exit 1; }}
            sleep .1
          done
        """,
        )
        require(
            self.sql("SELECT pg_is_in_recovery()", node=socket[1:]) == "f",
            "in recovery",
        )
        return socket[1:]

    def reverse(self):
        # A fresh physical copy includes the complete reverse delta and WAL.
        self.execute(
            "sh",
            "-ec",
            """
          pg_basebackup -U postgres -h /ipc/new -D /tmp/back -X stream -c fast
          pg_verifybackup /tmp/back
          mkdir /tmp/reverse
          pg_ctl -D /tmp/back -o '-k /tmp/reverse' -l /tmp/reverse/log -w start
        """,
        )
        return "tmp/reverse"

    def stop_writer(self):
        self.execute(
            "sh",
            "-ec",
            """if test -f /tmp/after_denial/data/postmaster.pid; then
          pg_ctl -D /tmp/after_denial/data -m fast -w stop
        fi
        if test -d /ipc/new; then rmdir /ipc/new; fi""",
        )
