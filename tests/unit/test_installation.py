"""Transactional installation and queue checks, invoked by verify-database.sh."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

from tests.cluster import isolated


def main():
    if not __debug__:
        raise RuntimeError("run without -O")
    socket = Path(os.environ["FS_SOCKET"])
    if not isolated(socket):
        raise RuntimeError("expected isolated test cluster")
    cargo_bin = shutil.which("cargo")
    psql_bin = shutil.which("psql")
    if cargo_bin is None or psql_bin is None:
        raise FileNotFoundError("cargo and psql executables must be on PATH")
    plan = subprocess.check_output(  # noqa: S603
        [cargo_bin, "run", "--quiet", "--offline", "--locked", "-p", "unidock-pg", "--bin", "migration-plan"],
        text=True,
    )
    entries = Path("migrations/pg19/SHA256SUMS").read_text().splitlines()
    history = "\n".join(f"{i}|{row.split()[0]}" for i, row in enumerate(entries, 1))
    read = "SELECT version,sha FROM install.history ORDER BY version;"

    def sql(statement, *, error=None, db="fs"):
        result = subprocess.run(  # noqa: S603
            [psql_bin, "-XAtq", "-v", "ON_ERROR_STOP=1", "-h", str(socket), "-U", "postgres", "-d", db, "-f", "-"],
            input=statement,
            text=True,
            capture_output=True,
        )
        if error is None:
            assert result.returncode == 0, result.stderr
        else:
            assert result.returncode == 3 and error in result.stderr, result.stderr
        return result.stdout.strip()

    assert sql(read) == history
    sql(plan)
    assert sql(read) == history
    for change, reason in [
        ("UPDATE install.history SET sha='broken' WHERE version=1", "unknown or changed"),
        ("DELETE FROM install.history WHERE version=1", "non-contiguous"),
        ("INSERT INTO install.history VALUES (999999,'extra')", "unknown or changed"),
    ]:
        # Inject only inside the installer transaction and verify complete rollback.
        sql(plan.replace("BEGIN;", f"BEGIN; {change};", 1), error=reason)
        assert sql(read) == history
    sql("CREATE DATABASE empty_install OWNER fs_owner;", db="postgres")
    prefix, end = plan.rsplit("COMMIT;", 1)
    assert not end.strip()
    sql(prefix + "SELECT 1/0; COMMIT;", error="division by zero", db="empty_install")
    assert (
        sql("SELECT to_regnamespace('fs') IS NULL AND to_regnamespace('install') IS NULL;", db="empty_install") == "t"
    )
    print(f"PASS {len(entries)} migrations, replay, checksum, gap, unknown version, atomic rollback")

    sql("CREATE DATABASE seed_check TEMPLATE fs;", db="postgres")
    try:
        subprocess.check_call([sys.executable, "-B", "-m", "ops.seed", "--socket", str(socket), "--db", "seed_check"])  # noqa: S603
        for _ in range(2):
            subprocess.check_call(  # noqa: S603
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "ops.seed",
                    "--socket",
                    str(socket),
                    "--db",
                    "seed_check",
                    "--with-extension",
                    "extensions/estimates",
                    "--with-extension",
                    "extensions/tz",
                ]
            )
        assert (
            sql(
                "SELECT count(*) FROM fs.pol_version WHERE activated_by='seed';",
                db="seed_check",
            )
            == "1"
        )
        assert (
            sql(
                "SELECT e.family || ':' || e.narrowing_only || ':' || h.status "
                "FROM fs.pol_extension_registration e JOIN fs.lib_handler h USING(spec) "
                "ORDER BY e.family;",
                db="seed_check",
            )
            == "estimates_domain:true:enabled\ntz_domain:true:enabled"
        )
        print("PASS idempotent core and extension SQL seeds")
    finally:
        sql("DROP DATABASE IF EXISTS seed_check;", db="postgres")

    setup = Path("tests/queue-fixture.sql").read_text()
    next_read = Path("crates/pg/sql/next.sql").read_text()
    metrics = Path("crates/pg/sql/metrics.sql").read_text()
    checks = f"""
    SET LOCAL ROLE coordinator;
    SELECT demand((SELECT count(*) FROM pending_read) = 10, 'pending');
    PREPARE take_next AS {next_read}
    EXECUTE take_next(ARRAY[]::text[]);
    EXECUTE take_next(ARRAY['4991']::text[]);
    EXPLAIN (ANALYZE, BUFFERS) EXECUTE take_next(ARRAY[]::text[]);
    RESET ROLE;
    UPDATE lib_revision SET revoked=true WHERE rev='4991';
    SET LOCAL ROLE coordinator;
    SELECT demand((SELECT count(*) FROM pending_read) = 9, 'revocation');
    EXECUTE take_next(ARRAY[]::text[]);
    RESET ROLE;
    UPDATE lib_replica SET state='lost';
    SET LOCAL ROLE coordinator;
    SELECT demand((SELECT count(*) FROM pending_read) = 9, 'lost still counted');
    {metrics}
    EXECUTE take_next(ARRAY[]::text[]);
    ROLLBACK;
    """  # noqa: S608  # test SQL from trusted crates/pg/sql fixtures
    lines = sql(setup + checks).splitlines()
    # First ready revision, an explicit skip, then a revocation. None has
    # a rebuild ticket yet. A lost replica must produce no additional row.
    assert [s for s in lines if s.partition("|")[0].isdigit()] == ["4991|0", "4992|0", "4992|0"], lines
    assert any('"queue": 9' in s and '"lost": 1' in s for s in lines), lines
    print("PASS 5000 revisions, duplicate receipt, building, failed, revoked, lost")
    print("\n".join(s for s in lines if "Execution Time" in s or "Filter: path_ok" in s))


if __name__ == "__main__":
    main()
