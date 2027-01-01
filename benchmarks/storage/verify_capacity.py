"""Capacity verification. No project argument: never attach to an existing installation."""

import json
import os
import time
from collections import defaultdict
from pathlib import Path

from adapters.host.client import HOST, LOCAL, page, read
from benchmarks.corpus import RUNS, check, encode, private, sha
from benchmarks.corpus.fixture import load_fixture_bytes
from benchmarks.corpus.run import PROJECT, app, memory, output, sql
from benchmarks.storage.storage_history import GIB, SAMPLES, capacity, execute, history, queue, sizes, stats, wal
from ops.scratch import Scratch
from ops.volumes import IMAGES, OWNERS, compose, docker, fresh, images, restore, save, utility

CLONE = PROJECT + "copy"
STEPS = [(5000, 2, 1, 50), (50000, 4, 2, 100), (500000, 8, 1, 500)]


def timed(samples, name, fn, *args):
    start = time.perf_counter_ns()
    result = fn(*args)
    samples[name].append((time.perf_counter_ns() - start) // 1000)
    return result


def send(name, key, user=LOCAL):
    response = docker(
        "run",
        "--rm",
        "--network",
        "none",
        "--pull=never",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--user",
        user,
        "-e",
        "FS_LOCAL=11001:33:local",
        "-e",
        "FS_HOST=11002:33:host",
        "-v",
        PROJECT + "_ipc:/ipc:ro",
        "-v",
        os.environ["FS_INPUT"] + ":/input:ro",
        IMAGES[0],
        "send",
        "/input/" + name,
        key,
        capture_output=True,
        timeout=45,
    )
    receipt = json.loads(response.stdout)["data"]
    check(receipt["state"] == "accepted" and receipt["replica_alive"], "receipt")
    return receipt


def inputs(path):
    path.mkdir(mode=0o755)
    path.chmod(0o755)
    book = load_fixture_bytes()
    (path / "book.xlsx").write_bytes(book)
    paths = []
    for n, depth, _, _ in STEPS + [(0, 2, 0, 0)]:
        for i in range(SAMPLES if n else 1):
            k = f"h{n}-{i}"
            chain = [dict(kind="bundle", id=f"{k}-{j}", version="a", inventory="test", ordinal=j) for j in range(depth)]
            paths.append(dict(occurrence=k, origin=chain))
            manifest = dict(
                v=1,
                delivery_key=k,
                version_no=1,
                sha=sha(book),
                bytes=len(book),
                acl="acl",
                external=dict(kind="document", object_key=k, version_key="1", occurrence=k),
                origin=chain,
            )
            (path / k).write_bytes(encode(manifest))
    for f in path.iterdir():
        f.chmod(0o444)
    os.environ.update(FS_INPUT=str(path), FS_ALLOWED_PATHS=json.dumps(paths))
    return dict(book_bytes=len(book), book_sha=sha(book))


def wait_idle():
    for _ in range(120):
        state = app("ready")
        check(state["ready"] and not any(state[k] for k in ("incomplete", "lost", "calls")), "ready")
        if not state["queue"]:
            return state
        time.sleep(0.1)
    raise TimeoutError("queue")


def capture(user, key):
    receipt = send("book.xlsx", key, user)
    wait_idle()
    first = read(user, receipt, page(limit=1))
    check(first["next"] is not None, "no cursor")
    continuation = page(first["next"], 1)
    address = app("snapshot", receipt["rev"], "F3", "sheet1")["address"]
    point = dict(address=address)
    item = read(user, receipt, point)
    check(item["item"]["value"]["cache"]["lexeme"] == "600", "wrong cell")
    return user, receipt, [(page(limit=1), first), (continuation, read(user, receipt, continuation)), (point, item)]


def replay(saved, error=None):
    user, receipt, cases = saved
    for query, expected in cases:
        got = read(user, receipt, query, project=CLONE, error=error)
        check(got == (None if error else expected), "restore mismatch")


def revoke(key, project=PROJECT):
    def command(service, *args):
        return json.loads(
            compose(project, "exec", "-T", service, "/unidock", *args, capture_output=True, timeout=30).stdout
        )

    epoch = command("policy", "revoke", f"host/bundle/{key}-0/a")["epoch"]
    if project == PROJECT:
        check(command("app", "reconcile")["epoch"] == epoch, "policy")
    return epoch


def read_io():
    return sum(
        int(s.split("=")[1])
        for s in output("exec", "-T", "db", "cat", "/sys/fs/cgroup/io.stat").split()
        if s.startswith("rbytes=")
    )


def evict():
    # Only fs.lib_block and its TOAST in this disposable cluster. One checkpoint
    # precedes the series. Leave indexes, catalogs and other page caches alone.
    paths = execute("""
    SELECT public.pg_buffercache_evict_relation(r),pg_relation_filepath(r)
    FROM (SELECT unnest(ARRAY[oid,reltoastrelid]) r FROM pg_class WHERE oid='fs.lib_block'::regclass) x;
    """).splitlines()
    check(len(paths) == 2, "eviction")
    for row in paths:
        path = row.split("|")[-1]
        check(path.startswith("base/") and all(p.isdigit() for p in path.split("/")[1:]), "relation")
        output(
            "exec",
            "-T",
            "db",
            "dd",
            "if=/var/lib/postgresql/19/docker/" + path,
            "of=/dev/null",
            "iflag=nocache",
            "count=0",
            "status=none",
        )


def text_case(path, n, size):
    name = f"doc{n}.txt"
    data = (f"storageprobe{n} " + "x" * size).encode()
    (path / name).write_bytes(data)
    (path / name).chmod(0o444)
    start = time.monotonic()
    receipt = send(name, f"doc{n}")
    wait_idle()
    ms = round(1000 * (time.monotonic() - start))
    check(read(LOCAL, receipt, page())["items"], "text")
    return dict(bytes=len(data), through_idle_ms=ms)


def measure(n, local):
    samples: defaultdict[str, list[int]] = defaultdict(list)
    lsn = sql("SELECT pg_current_wal_insert_lsn()")
    receipts = []
    for i in range(SAMPLES):
        k = f"h{n}-{i}"
        receipt = timed(samples, "send", send, "book.xlsx", "@/input/" + k, HOST)
        receipts.append((k, receipt))
    wait_idle()
    first_wal = wal(lsn)
    lsn = sql("SELECT pg_current_wal_insert_lsn()")
    for k, receipt in receipts:
        check(timed(samples, "repeat", send, "book.xlsx", "@/input/" + k, HOST) == receipt, "G1 replay")
    repeat_wal = wal(lsn)
    for k, _ in receipts:
        timed(samples, "revoke_reconcile", revoke, k)
    check(
        int(
            sql(
                "SELECT count(*) FROM lib_revision JOIN host_refs USING(rev,doc) WHERE revoked "  # noqa: S608
                f"AND occurrence LIKE 'h{n}-%'"
            )
        )
        == SAMPLES,
        "revoke count",
    )
    read(HOST, receipts[-1][1], page(), error="Denied")
    app("library", "local", "index")
    lookup = ("library", "local", "lookup", '{"term":"600","mode":"literal","limit":8}')
    reference = app(*lookup)
    check(reference["found"] and not reference["more"], "lookup")
    user, receipt, queries = local
    point, expected = queries[-1]
    execute("CHECKPOINT;")
    physical = []
    for _ in range(SAMPLES):
        check(timed(samples, "lookup", app, *lookup) == reference, "search drift")
        state = timed(samples, "ready", app, "ready")
        check(state["ready"] and not state["queue"] and not state["calls"], "busy")
        evict()
        before = read_io()
        check(timed(samples, "first", read, user, receipt, point) == expected, "first")
        physical.append(read_io() - before)
        check(timed(samples, "warm", read, user, receipt, point) == expected, "warm")
    check(min(physical) > 0, "no device read after eviction")
    return dict(
        us={k: stats(v) for k, v in samples.items()},
        first_db_rbytes=physical,
        first_wal=first_wal,
        repeat_wal=repeat_wal,
        hits=reference["found"],
    )


def disk(project):
    return {
        key: int(utility(project, key, "du", "-s", "-B1", "/store", capture_output=True).stdout.split()[0])
        for key in OWNERS
    }


def recovery(root, local, host):
    path = root / "backup"
    capacity(2 * sum(disk(PROJECT).values()) + GIB)
    start = time.monotonic()
    save(PROJECT, path)
    for file in path.iterdir():
        with file.open("rb") as f:
            os.fsync(f.fileno())
    save_ms = round(1000 * (time.monotonic() - start))
    files = {f.name: f.stat().st_size for f in path.iterdir()}
    for file in path.glob("*.tar"):
        with file.open("rb") as f:
            os.posix_fadvise(f.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)

    def io_bytes():
        return int(
            next(
                line.split()[1]
                for line in Path("/proc/self/io").read_text().splitlines()
                if line.startswith("read_bytes:")
            )
        )

    before = io_bytes()
    start = time.monotonic()
    restore(CLONE, path)
    restore_ms = round(1000 * (time.monotonic() - start))
    physical = io_bytes() - before
    replay(local)
    replay(host)
    epoch = revoke("h0-0", CLONE)
    replay(local, "offline")
    replay(host, "offline")
    result = compose(CLONE, "exec", "-T", "app", "/unidock", "reconcile", capture_output=True)
    check(json.loads(result.stdout)["epoch"] == epoch, "clone reconcile")
    replay(host, "Denied")
    replay(local)
    check(app("ready")["epoch"] == epoch - 1, "source changed")
    source, clone = disk(PROJECT), disk(CLONE)
    peak = sum(source.values()) + sum(clone.values()) + sum(files.values())
    return dict(
        save_ms=save_ms,
        restore_ms=restore_ms,
        archive=files,
        restore_driver_read_bytes=physical,
        source=source,
        restored=clone,
        peak_sample_bytes=peak,
        epoch=epoch,
        matched=6,
        blocked_before=6,
        denied_after=3,
        independent_after=3,
    )


def run(root):
    for k in ("FS_RUNTIME", "FS_LOCAL", "FS_HOST", "FS_CLIENT_USER"):
        os.environ.pop(k, None)
    sample = inputs(root / "inputs")
    result = dict(
        protocol="storage/12",
        cpu=next(
            s.split(":")[1].strip()
            for s in Path("/proc/cpuinfo").read_text().splitlines()
            if s.startswith("model name")
        ),
        mem_kib=int(Path("/proc/meminfo").read_text().split()[1]),
        images=images(),
        start=capacity(3 * GIB),
        sample=sample,
        steps=[],
    )
    fresh(PROJECT)
    fresh(CLONE)
    try:
        output("up", "-d", "--wait")
        execute("CREATE EXTENSION pg_buffercache WITH SCHEMA public;")
        result["postgres"] = sql("SHOW server_version")
        local = capture(LOCAL, "local")
        host = capture(HOST, "@/input/h0-0")
        previous = 0
        for n, levels, copies, pending in STEPS:
            print("step", n)
            step = dict(history=n, start=capacity(3 * (GIB + n * 4096)))
            step["seed"] = history(previous, n, levels, copies)
            step["queue"] = queue(pending, levels)
            print(step)
            step["text"] = text_case(root / "inputs", n, {5000: 1024, 50000: 65536, 500000: 262144}[n])
            step.update(measure(n, local))
            step.update(
                fs=sizes(),
                storage=app("storage"),
                disk=disk(PROJECT),
                memory_peak={s: memory(s) for s in ("app", "db", "policy")},
                end=capacity(),
            )
            result["steps"].append(step)
            print(json.dumps(step))
            previous = n
        result["recovery"] = recovery(root, local, host)
        result["end"] = capacity()
        dest = RUNS / (PROJECT + "-capacity.json")
        dest.write_text(json.dumps(result, indent=2) + "\n")
        print("PASS", dest)
    finally:
        for name in (CLONE, PROJECT):
            compose(name, "down", "-v")


if __name__ == "__main__":
    os.umask(0o077)
    private(RUNS)
    with Scratch() as tmp:
        run(Path(tmp))
