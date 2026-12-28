"""Private PG19 fixture, invoked only by the fresh-project supervisor."""

import io
import json
import shutil
import subprocess
import tarfile
import time
from pathlib import Path

from benchmarks.corpus import ROOT, RUNS, check
from benchmarks.corpus.run import PROJECT, sql
from ops.volumes import compose, utility

GIB = 1 << 30
SAMPLES = 20


def capacity(extra=0):
    free = shutil.disk_usage(RUNS).free
    available = (
        int(
            next(
                line.split()[1]
                for line in Path("/proc/meminfo").read_text().splitlines()
                if line.startswith("MemAvailable:")
            )
        )
        * 1024
    )
    check(free >= 16 * GIB + extra and available >= 2 * GIB, "reserve")
    return dict(free=free, available=available)


def execute(script, *args):
    proc = compose(
        PROJECT,
        "exec",
        "-T",
        "db",
        "psql",
        "-XAtq",
        "-v",
        "ON_ERROR_STOP=1",
        "-U",
        "postgres",
        "-d",
        "fs",
        *args,
        "-f",
        "-",
        input="SET search_path=pg_catalog,fs,public; SET statement_timeout=60000;\n" + script,
        text=True,
        stdout=subprocess.PIPE,
        timeout=150,
    )
    return proc.stdout.strip()


def stats(values):
    seq = sorted(values)
    check(len(seq) == SAMPLES and seq[0] > 0, "missing sample")
    return dict(n=len(seq), p50=seq[9], p95=seq[18], maximum=seq[-1])


def wal(start):
    return int(sql(f"SELECT pg_wal_lsn_diff(pg_current_wal_insert_lsn(),'{start}')"))


def history(previous, n, levels, copies):
    # At most 5000 tiny real objects. Never write into a service project.
    start = time.monotonic()
    lsn = sql("SELECT pg_current_wal_insert_lsn()")
    body = io.BytesIO()
    with tarfile.open(fileobj=body, mode="w") as archive:
        for i in range(previous // 100 + 1, n // 100 + 1):
            name = f"sample{i}"
            info = tarfile.TarInfo(name)
            info.size = len(name)
            info.mode = 0o400
            archive.addfile(info, io.BytesIO(name.encode()))
    utility(
        PROJECT,
        "originals",
        "tar",
        "-C",
        "/store",
        "--keep-old-files",
        "--no-same-owner",
        "-xf",
        "-",
        write=True,
        input=body.getvalue(),
    )
    script = (ROOT / "benchmarks/sql/storage-history.sql").read_text()
    for lo in range(previous + 1, n + 1, 10000):
        capacity()
        hi = min(n, lo + 9999)
        execute(script, "-v", f"lo={lo}", "-v", f"hi={hi}", "-v", f"levels={levels}", "-v", f"copies={copies}")
        if hi % 50000 == 0:
            print("history", hi)
    execute("ANALYZE;")
    check(
        int(sql("SELECT count(*) FROM lib_snapshot WHERE snap LIKE 'hist%' AND state='sealed'")) == n,
        "incomplete history",
    )
    return dict(
        load_ms=round((time.monotonic() - start) * 1000),
        wal=wal(lsn),
        depth_max_added=levels - 1,
        receipts_per_added=copies,
        receipts=int(sql("SELECT count(*) FROM lib_acquisition WHERE source='lab'")),
    )


def queue(count, depth):
    # Pending rows live only in this connection. The real worker cannot
    # consume them. Measure the unmodified query under the coordinator role.
    query = (ROOT / "crates/pg/sql/next.sql").read_text()
    seed = f"""
    BEGIN;
    INSERT INTO lib_document SELECT 'wait'||i FROM generate_series(1,{count}) i;
    INSERT INTO lib_revision(rev,doc,version_no,parent,entry_no,depth,acl,sha,availability,retain_to)
    SELECT 'wait'||i,'wait'||i,1,(SELECT rev FROM lib_revision WHERE depth={depth - 1} ORDER BY rev LIMIT 1),i+10,
           {depth},'acl',sha256('sample1'),'held','infinity' FROM generate_series(1,{count}) i;
    INSERT INTO lib_acquisition(source,delivery_key,request_sha,rev,retain_to,source_proof,received_at)
    SELECT 'lab','wait'||i,sha256('probe'),'wait'||i,'infinity','{{}}',now()+i*interval '1 second'
    FROM generate_series(1,{count}) i;
    SET LOCAL ROLE coordinator;
    SET LOCAL statement_timeout=5000;
    SELECT count(*) FROM pending_read;
    PREPARE pick AS {query}
    EXECUTE pick;
    """  # noqa: S608  # benchmark script with integer count/depth params
    lines = execute(seed + "\\timing on\n" + "EXECUTE pick;\n" * SAMPLES + "\\timing off\nROLLBACK;").splitlines()
    check(
        lines[0] == str(count) and lines[1:] and lines[1] == "wait1" and lines[2::2] == ["wait1"] * SAMPLES,
        "unexpected pending order",
    )
    return dict(pending=count, depth=depth, pick_us=stats([round(float(s.split()[1]) * 1000) for s in lines[3::2]]))


def sizes():
    return json.loads(
        sql("""WITH rel AS (
      SELECT pg_total_relation_size(oid) total, pg_indexes_size(oid) indexes,
             coalesce(pg_total_relation_size(nullif(reltoastrelid,0)),0) toast
      FROM pg_class WHERE relnamespace='fs'::regnamespace AND relkind='r')
      SELECT json_build_object('total',sum(total),'indexes',sum(indexes),'toast_with_index',sum(toast),
      'heap_aux',sum(total-indexes-toast),'database',pg_database_size(current_database()),
      'wal_files',(SELECT sum(size) FROM pg_ls_waldir())) FROM rel""")
    )
