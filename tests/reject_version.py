"""Optional regression on a second disposable local server, without any service DSN."""

import os
from pathlib import Path
from subprocess import run
from tempfile import TemporaryDirectory

pg = Path("/usr/lib/postgresql/18/bin")
if not (pg / "initdb").exists():
    print("PG18 unavailable. Only the Rust version guard will be tested.")
    raise SystemExit(0)

with TemporaryDirectory(prefix="fs-version-", dir=Path(__file__).resolve().parents[1] / "target") as work:
    data = Path(work) / "data"

    def local(binary, *args, check=True):
        return run(  # noqa: S603
            [pg / binary, *args], env={"LC_ALL": "C", "HOME": work}, capture_output=True, text=True, check=check
        )

    local("initdb", "-D", data, "-U", "postgres", "-A", "trust", "--encoding=UTF8", "--locale=C")
    ctl = ["-D", data, "-w"]
    try:
        local(
            "pg_ctl",
            *ctl,
            "-l",
            os.path.join(work, "server.log"),
            "-o",
            f"-k {work} -c listen_addresses= -c unix_socket_permissions=0700",
            "start",
        )
        opts = ["-X", "-qAt", "-h", work, "-p", "5432", "-U", "postgres", "-d", "postgres", "-v", "ON_ERROR_STOP=1"]
        for path in ["tests/bootstrap.sql", "migrations/pg19/001_lib.sql"]:
            result = local("psql", *opts, "-f", path, check=False)
            if result.returncode != 3 or "PostgreSQL 19 UTF8 required" not in result.stderr:
                raise RuntimeError(f"guard failed in {path}")
        result = local(
            "psql",
            *opts,
            "-c",
            """SELECT count(*) FROM pg_roles WHERE rolname LIKE 'fs_%';
            SELECT count(*) FROM pg_namespace WHERE nspname='fs';
            SELECT count(*) FROM pg_database WHERE datname IN ('fs','recipient')""",
        )
        if result.stdout.split() != ["0"] * 3:
            raise RuntimeError("foreign version was modified")
        print(local("postgres", "-V").stdout.strip(), "rejected before bootstrap and A1")
    finally:
        if (data / "postmaster.pid").exists():
            local("pg_ctl", *ctl, "-m", "fast", "stop")
