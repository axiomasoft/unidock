"""Offline stages. Only the trusted Compose driver gets the local Docker socket."""
from collections import Counter
import contextlib
import io
import hashlib
import zlib
import json
import os
from pathlib import Path
import resource
import secrets
import stat
import struct
import subprocess
import sys
import tempfile
import time
import zipfile

from benchmarks.corpus import (ARCHIVE, PROFILE, ROOT, RUNS, check, documents, encode, prepare,
                    private, publish, scan, sha, summary)
from ops.volumes import IMAGE_TAG, IMAGES, compose, fresh, images

# PROFILE belongs to the immutable corpus/1 inventory. Version the runtime separately.
RUNTIME = {"sender": 12 << 20, "local_capacity_bytes": 32 << 20}
WORK = Path("/work")
PROJECT = "fs03" + secrets.token_hex(6)


def sandbox(step, work, *mounts):
    subprocess.run(["bwrap", "--unshare-net", "--unshare-pid", "--die-with-parent",
                    "--ro-bind", "/usr", "/usr", "--ro-bind", "/etc", "/etc",
                    "--symlink", "usr/lib", "lib", "--symlink", "usr/lib64", "lib64",
                    "--symlink", "usr/bin", "bin", "--dev", "/dev", "--proc", "/proc",
                    "--tmpfs", "/tmp", "--ro-bind", ROOT / "ops", "/lab/project/ops",
                    "--ro-bind", ROOT / "adapters", "/lab/project/adapters",
                    "--ro-bind", ROOT / "benchmarks", "/lab/project/benchmarks",
                    "--bind", work, WORK, *mounts, "--chdir", "/lab/project",
                    "python3", "-Bu", "-m", "benchmarks.corpus.run", step],
                   env={"PATH": "/usr/bin:/bin", "HOME": "/tmp", "LANG": "C.UTF-8", "FS_IMAGE_TAG": IMAGE_TAG}, check=True)


def offline():
    inputs = prepare()
    private(RUNS)
    with tempfile.TemporaryDirectory(dir=RUNS) as temp:
        tmp = Path(temp)
        sandbox("reload", tmp, "--ro-bind", ARCHIVE, "/archive")
        run = tmp / "run"
        sandbox("bench", run, "--ro-bind", inputs / "common", "/inputs/common",
                "--ro-bind", inputs / "estimates", "/inputs/estimates",
                "--ro-bind", ROOT / "deploy", "/lab/project/deploy",
                "--ro-bind", "/sys/fs/cgroup", "/sys/fs/cgroup",
                "--ro-bind", "/var/run/docker.sock", "/var/run/docker.sock")
        sandbox("score", tmp, "--ro-bind", inputs / "common", "/inputs/common",
                "--ro-bind", inputs / "estimates", "/inputs/estimates")
        result = json.loads((tmp / "report.json").read_bytes())
        dest = RUNS / (result["project"] + ".json")
        check(not dest.exists(), "report collision")
        (tmp / "report.json").rename(dest)
        print("PASS", dest, sha(dest.read_bytes()))


def reload():
    index, files = scan(Path("/archive"), True)
    check(publish(WORK, files) == "published" and publish(WORK, files) == "unchanged", "reload")
    run = WORK / "run"
    run.mkdir()
    # Do not expose selection, split, label paths, families or expected counts.
    (run / "inputs.json").write_bytes(encode([
        {k: row[k] for k in ("file", "sha", "bytes", "format")}
        for row in documents(index)]))
    print("offline reload", summary(index, files))


def expand(raw, seen, members=None):
    """No filesystem extraction. Preserve ordinal chains including failed siblings."""
    entries: list[dict[str, object]] = []
    remaining = PROFILE["expanded"]

    def visit(data, origin):
        nonlocal remaining
        if len(origin) >= PROFILE["depth"]:
            return "depth_limit"
        # A truncated outer archive may still contain the intact directory of
        # an inner ZIP. Require a complete end record in this bounded stream.
        end = data.rfind(b"PK\x05\x06", max(0, len(data) - 65557))
        if end < 0 or end + 22 > len(data):
            return "missing_directory"
        size, offset, comment = struct.unpack_from("<IIH", data, end + 12)
        if end + 22 + comment != len(data) or offset + size != end:
            return "missing_directory"
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                if len(entries) + len(archive.infolist()) > PROFILE["entries"]:
                    return "entry_limit"
                for i, member in enumerate(archive.infolist()):
                    if len(entries) >= PROFILE["entries"]:
                        return "entry_limit"
                    path = origin + [i]
                    entry = dict(origin=path, declared=member.file_size)
                    entries.append(entry)
                    name = member.filename
                    if member.flag_bits & 1:
                        entry["state"] = "encrypted"
                    elif (name.startswith("/") or ".." in name.split("/") or "\\" in name
                          or stat.S_ISLNK(member.external_attr >> 16)):
                        entry["state"] = "unsafe"
                    elif member.is_dir():
                        entry["state"] = "directory"
                    elif member.file_size > remaining:
                        entry["state"] = "size_limit"
                    else:
                        remaining -= member.file_size
                        try:
                            with archive.open(member) as f:
                                body = f.read(member.file_size + 1)
                            check(len(body) == member.file_size, "member length")
                        except (zipfile.BadZipFile, EOFError, ValueError, NotImplementedError, zlib.error) as exc:
                            entry["state"] = "crc_mismatch" if "CRC" in str(exc) else "corrupt"
                            continue
                        digest = sha(body)
                        entry.update(sha=digest, bytes=len(body))
                        if name.lower().endswith(".zip"):
                            entry["state"] = visit(body, path)
                        else:
                            entry["state"] = "duplicate" if digest in seen else "read"
                            # Only the host can attest ancestry. Never deliver a child as direct.
                            if members is None:
                                entry["delivery"] = "origin_denied"
                            else:
                                members[tuple(path)] = body
                        seen.add(digest)
        except zipfile.BadZipFile:
            return "missing_directory"
        return "nested"

    state = visit(raw, [])
    return dict(state=state, entries=entries)


def output(*args, timeout=100):
    return compose(PROJECT, *args, capture_output=True, timeout=timeout, text=True).stdout.strip()


def sql(statement):
    return output("exec", "-T", "db", "psql", "-XAtq", "-v", "ON_ERROR_STOP=1",
                  "-U", "postgres", "-d", "fs", "-c",
                  "BEGIN READ ONLY; SET search_path=fs,pg_catalog;" + statement)


def app(*args, timeout=100):
    return json.loads(output("exec", "-T", "app", "/unidock", *args, timeout=timeout))


def send(row, raw):
    cmd = ["docker", "run", "--rm", "-i", "--network", "none", "--pull=never",
           "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
           "--user", "11001:33", "-e", "FS_LOCAL=11001:33:local", "-e", "FS_HOST=11002:33:host",
           "-v", PROJECT + "_ipc:/ipc:ro", IMAGES[0], "send", "/dev/stdin", row["sha"]]
    p = subprocess.run(cmd, input=raw, capture_output=True, timeout=65)
    if len(raw) > RUNTIME["sender"]:
        check(p.returncode == 1 and p.stderr.strip() == b"Error: Limit", "missing client Limit")
        return {"result": "Limit"}
    if not p.stdout:
        raise RuntimeError(f"sender failed {p.returncode} {p.stderr[:100]!r}")
    reply = json.loads(p.stdout)
    if reply["status"] == "error":
        check(p.returncode == 2 and reply["error"] in
              ("unsupported", "ambiguous", "encrypted", "requires_expansion", "Limit", "Denied"),
              f"unexpected refusal {reply['error']}")
        return {"result": reply["error"]}
    receipt = reply["data"]
    check(p.returncode == 0 and receipt["state"] == "accepted" and receipt["replica_alive"], "G1")
    return dict(result="accepted", receipt=receipt)


# Administrative observation export on the fresh, single-epoch lab only. No labels here.
BLOCKS = """
SELECT json_build_array(encode(r.sha,'hex'),b.part,b.codec,b.raw_size,encode(b.raw_sha,'hex'),encode(b.body,'hex'))
FROM lib_block b JOIN lib_head h USING(snap)
JOIN lib_revision r USING(rev) JOIN lib_gate g ON g.ready AND g.epoch=1
WHERE path_ok(r.rev) AND (SELECT bool_and(readable(h.snap,a.ref) AND a.locator=b.bounds)
 FROM lib_anchor a WHERE (a.snap,a.part,a.n)=(b.snap,b.part,b.n))
 AND b.codec IN ('json1','zstd1') AND b.packed_sha=sha256(b.body)
 AND (b.codec='zstd1' OR (b.raw_sha=b.packed_sha AND b.raw_size=octet_length(b.body)))
ORDER BY r.sha,b.part,b.n
"""
CATALOG = """
SELECT json_build_object('id',encode(r.sha,'hex'),'bytes',b.bytes,'rev',r.rev,'snap',s.snap,
 'state',s.state,'reason',s.reason,'inventory',s.inventory,'expected',s.expected,
 'parts',(SELECT coalesce(json_agg(json_build_array(part,state,reason,blocks)
 ORDER BY ordinal),'[]') FROM lib_part WHERE snap=s.snap))
FROM lib_revision r JOIN lib_blob b USING(sha) JOIN lib_snapshot s USING(rev)
WHERE path_ok(r.rev) ORDER BY r.sha
"""


def _decode_block(codec, raw_size, raw_sha, body_hex, zstd_dctx):
    packed = bytes.fromhex(body_hex)
    if codec == "json1":
        raw = packed
    elif codec == "zstd1":
        if zstd_dctx is not None:
            raw = zstd_dctx.decompress(packed, max_output_size=raw_size)
        else:
            raw = subprocess.run(["zstd", "-dc"], input=packed, capture_output=True, check=True).stdout
    else:
        raise ValueError(f"unsupported block codec {codec}")
    check(len(raw) == raw_size and sha(raw) == raw_sha, "block integrity")
    return raw


def export(turn):
    # Bound memory independently of the size of the aggregate JSON export.
    try:
        import zstandard
        zstd_dctx = zstandard.ZstdDecompressor()
    except ImportError:
        zstd_dctx = None
    raw_path = WORK / "blocks.raw"
    try:
        with raw_path.open("wb") as target:
            compose(PROJECT, "exec", "-T", "db", "psql", "-XAtq", "-v", "ON_ERROR_STOP=1",
                    "-U", "postgres", "-d", "fs", "-c",
                    "BEGIN READ ONLY; SET search_path=fs,pg_catalog;" + BLOCKS,
                    stdout=target, timeout=180)
        digest = hashlib.sha256()
        count = 0
        with contextlib.ExitStack() as stack:
            stream = stack.enter_context(raw_path.open("rb"))
            obs_file = stack.enter_context((WORK / "observations").open("wb")) if turn == 1 else None
            for line in stream:
                rev_sha, part, codec, raw_size, raw_sha, body_hex = json.loads(line)
                raw = _decode_block(codec, raw_size, raw_sha, body_hex, zstd_dctx)
                out_line = (
                    b"["
                    + json.dumps(rev_sha).encode("utf-8")
                    + b","
                    + json.dumps(part, ensure_ascii=False).encode("utf-8")
                    + b","
                    + raw
                    + b"]"
                )
                if count:
                    digest.update(b"\n")
                digest.update(out_line)
                if obs_file is not None:
                    obs_file.write(out_line + b"\n")
                count += 1
        return count, digest.hexdigest()
    finally:
        raw_path.unlink(missing_ok=True)


def capture(rows, turn):
    for _ in range(600):
        if sql("SELECT count(*) FROM lib_snapshot WHERE state IN ('sealed','failed')") == str(len(rows)):
            break
        time.sleep(.1)
    else:
        raise TimeoutError("queue not drained")
    check(app("verify-store") is True, "readback")
    metrics = app("ready")
    check(sql("SELECT (SELECT count(*) FROM wrk_run) + (SELECT count(*) FROM wrk_attempt) + "
              "(SELECT count(*) FROM wrk_ledger) + (SELECT count(*) FROM wrk_verdict)") == "0",
          "expected native-only run, unexpected analysis, billing or confirmation")
    check(metrics["epoch"] == 1 and metrics["calls"] == metrics["queue"] == 0, "barrier")
    catalog = [json.loads(line) for line in sql(CATALOG).splitlines()]
    check(len(catalog) == len(rows) == int(sql("SELECT count(*) FROM lib_revision"))
          == int(sql("SELECT count(*) FROM lib_replica WHERE state='held'")), "revision count")
    for record in catalog:
        row = rows[record["id"]]
        check(record["rev"] == row["receipt"]["rev"] and record["bytes"] == row["bytes"],
              "revision mismatch")
        if record["state"] == "sealed":
            check(record["expected"] == len(record["parts"]), "inventory")
    if turn == 1:
        loc = sql("SELECT json_build_array(encode(r.sha,'hex'),p.locator) FROM lib_part p "
                  "JOIN lib_head USING(snap) JOIN lib_revision r USING(rev) WHERE path_ok(r.rev) "
                  "AND readable(snap) ORDER BY r.sha,p.ordinal")
        (WORK / "locations").write_text(loc)
    count, blocks = export(turn)
    check(count == sum(p[3] for r in catalog if r["state"] == "sealed"
          for p in r["parts"]), "incomplete block export")
    check(app("ready") == metrics, "epoch changed")
    return catalog, blocks, metrics


def memory(service):
    cid = output("ps", "-q", service)
    path = next(Path("/sys/fs/cgroup").glob(f"**/docker-{cid}.scope/memory.peak"), None)
    if not path:
        path = Path("/sys/fs/cgroup/docker") / cid / "memory.peak"
    return int(path.read_text()) if path.exists() else None


def bench():
    check(not Path("/archive").exists() and not (WORK / "archive").exists()
          and not Path("/home").exists(), "unexpected source or evaluator mount")
    rows = json.loads((WORK / "inputs.json").read_bytes())
    ids = images()
    fresh(PROJECT)
    print("clean project", PROJECT, ids)
    passes: list[dict[str, object]] = []
    check(len(rows) == 71 and len({r["sha"] for r in rows}) == 71, "source identity")
    check(sorted(r["format"] for r in rows if r["bytes"] > PROFILE["sender"]) ==
          ["gsfx", "pdf"], "oversize cases")
    check(all(r["bytes"] <= RUNTIME["sender"] for r in rows), "runtime input limit")
    os.environ["FS_RUNTIME"] = json.dumps({"local_capacity_bytes": RUNTIME["local_capacity_bytes"]})
    try:
        compose(PROJECT, "up", "-d", "--wait", "--wait-timeout", "55")
        check(sql("SELECT count(*) FROM lib_revision") == "0", "not empty")
        lsn = sql("SELECT pg_current_wal_insert_lsn()")
        for turn in (1, 2):
            start = time.monotonic()
            results = {}
            elapsed = {}
            for row in rows:
                t = time.monotonic()
                raw = (Path("/inputs") / row["file"]).read_bytes()
                key = row["sha"]
                check(len(raw) == row["bytes"] and sha(raw) == key, "input")
                result = send(row, raw)
                result["bytes"] = len(raw)
                if row["format"] == "zip":
                    result["archive"] = expand(raw, {r["sha"] for r in rows})
                results[key] = result
                elapsed[key] = round(time.monotonic()-t, 4)
                if len(results) % 10 == 0:
                    print("pass", turn, len(results), Counter(r["result"] for r in results.values()))
            accepted = {k: v for k, v in results.items() if "receipt" in v}
            catalog, blocks, metrics = capture(accepted, turn)
            check(metrics["replays"] == (turn-1)*len(accepted), "replay count")
            fingerprint = sha(encode([results, catalog, blocks]))
            # Stable across clean installations. Exclude generated IDs and timing.
            content = sha(encode([{k: v["result"] for k, v in results.items()},
                                  [{k: v for k, v in r.items() if k not in ("rev", "snap")}
                                   for r in catalog], blocks]))
            if turn == 2:
                check(fingerprint == passes[0]["fingerprint"], "replay changed corpus")
            data = dict(seconds=round(time.monotonic()-start, 3), sender_seconds=elapsed,
                        fingerprint=fingerprint, content=content, revisions=len(catalog), metrics=metrics,
                        original_bytes=sum(r["bytes"] for r in catalog),
                        wal_bytes=int(sql(f"SELECT pg_wal_lsn_diff(pg_current_wal_insert_lsn(),'{lsn}')")),
                        block_bytes=int(sql("SELECT pg_total_relation_size('lib_block')")),
                        index_bytes=int(sql("SELECT sum(pg_indexes_size(oid)) FROM pg_class WHERE relnamespace='fs'::regnamespace AND relkind='r'")),
                        database_bytes=int(sql("SELECT pg_database_size('fs')")),
                        app_peak=memory("app"), db_peak=memory("db"),
                        driver_peak_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
            passes.append(data)
            print("pass", turn, {k: v for k,v in data.items() if k != "sender_seconds"})
        check(images() == ids, "image changed")
        (WORK / "run.json").write_bytes(encode(dict(project=PROJECT, images=ids, passes=passes, runtime=RUNTIME,
                                                   catalog=catalog, results=results)))
    finally:
        compose(PROJECT, "down", "-v")


if __name__ == "__main__":
    os.umask(0o077)
    check(not Path("/home").exists(), "host home visible")
    if sys.argv[1] == "score":
        from benchmarks.corpus.score import score
        score(WORK)
    else:
        {"bench": bench, "reload": reload}[sys.argv[1]]()
