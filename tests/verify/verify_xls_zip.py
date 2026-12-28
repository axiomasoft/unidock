"""D18 exercise. Only the test host sees ZIP bytes, ordinals and the outbox."""

import json
import os
import subprocess
import time
import warnings
import zipfile
from io import BytesIO
from pathlib import Path

from benchmarks.corpus import RUNS, check, encode, prepare, private, sha
from benchmarks.corpus.run import PROJECT, app, expand, output, sql
from ops.scratch import Scratch
from ops.volumes import compose, fresh


def archive(name, bodies):
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as z, warnings.catch_warnings():
        warnings.filterwarnings("ignore", "Duplicate name", UserWarning)
        for body in bodies:
            z.writestr(zipfile.ZipInfo(name), body)
    return buf.getvalue()


def paths(book):
    inner = archive("book.xls", [book])
    outer = archive("same.zip", [inner, inner])
    members = {}
    manifest = expand(outer, set(), members)
    check(list(members) == [(0, 0), (1, 0)] and list(members.values()) == [book, book], "duplicate member coverage")
    check([e["state"] for e in manifest["entries"]] == ["nested", "read", "nested", "duplicate"], "physical entries")
    broken = bytearray(inner)
    broken[broken.index(book)] ^= 1
    damaged = {}
    report = expand(archive("same.zip", [bytes(broken), inner]), set(), damaged)
    check(report["entries"][1]["state"] == "crc_mismatch" and damaged == {(1, 0): book}, "bad CRC or lost sibling")
    check(expand(outer[:-22], set())["state"] == "missing_directory", "truncation")
    inventory = sha(encode(manifest))
    children = sha(encode(expand(inner, set())))
    for (i, j), raw in members.items():
        # Distinct host objects even though both inner ZIP streams are identical.
        origin = [
            dict(kind="bundle", id="root", version=sha(outer), ordinal=i, inventory=inventory),
            dict(kind="bundle", id=f"inner{i}", version=sha(inner), ordinal=j, inventory=children),
        ]
        yield dict(occurrence=f"slot{i}", origin=origin), raw


def execute(statement):
    return output(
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
        "-c",
        "SET search_path=fs,pg_catalog;" + statement,
    )


def refusal(*args):
    try:
        compose(PROJECT, *args, capture_output=True, timeout=65)
    except subprocess.CalledProcessError as e:
        return e
    raise AssertionError("access granted")


def send(slot, denied=False):
    args = [
        "run",
        "--rm",
        "--no-deps",
        "--user",
        "11002:33",
        "client",
        "send",
        "/input/" + slot + ".xls",
        "@/input/" + slot,
    ]
    if denied:
        p = refusal(*args)
        check(p.returncode and json.loads(p.stdout)["error"] == "Denied", "origin accepted")
        return
    return json.loads(output(*args))["data"]["rev"]


def read(addr, denied=False):
    if denied:
        p = refusal("exec", "-T", "app", "/unidock", "read", addr)
        check(p.returncode and b"Denied" in p.stderr, "revoked address")
        return
    return app("read", addr)


def snapshot(rev):
    for _ in range(60):
        s = app("snapshot", rev, "E2", "sheet1")
        if s["state"] == "sealed":
            check([p["state"] for p in s["parts"]] == ["gap", "empty", "empty"], "part states")
            return json.dumps(s["address"])
        time.sleep(0.1)
    raise TimeoutError("unsealed")


def resume():
    # Delay the second lease in this disposable database, after committing sheet1.
    execute("""CREATE FUNCTION fs.hold_second() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN PERFORM pg_sleep(6); RETURN NEW; END $$;
        CREATE TRIGGER hold_second BEFORE UPDATE ON wrk_job FOR EACH ROW
        WHEN (NEW.part='sheet2' AND NEW.state='leased') EXECUTE FUNCTION fs.hold_second()""")
    rev = send("slot0")
    prefix = """SELECT string_agg(eid::text,',' ORDER BY n) FROM wrk_event
        WHERE kind='block.stored' AND part='sheet1'"""
    for _ in range(50):
        if sql("SELECT count(*) FROM wrk_job WHERE part='sheet1' AND state='done'") == "1":
            break
    else:
        raise TimeoutError("first part")
    proof = sql(prefix)
    check(proof and sql("SELECT count(*) FROM wrk_job WHERE state='done'") == "1", "cut")
    output("kill", "-s", "SIGKILL", "app")
    execute("DROP TRIGGER hold_second ON wrk_job; DROP FUNCTION fs.hold_second()")
    check(sql("SELECT count(*) FROM wrk_job WHERE state='done'") == "1", "missed cut")
    output("up", "-d", "--no-deps", "--wait", "app")
    addr = snapshot(rev)
    check(sql(prefix) == proof and send("slot0") == rev, "prefix changed")
    return addr


def run(directory):
    book = (prepare() / "estimates/EST-XLS-SSR-002.xls").read_bytes()
    allowed = []
    directory.chmod(0o755)
    for path, data in paths(book):
        allowed.append(path)
        key = path["occurrence"]
        cmd = dict(
            v=1,
            acl="acl",
            delivery_key=key,
            version_no=1,
            bytes=len(data),
            sha=sha(data),
            external=dict(kind="document", object_key="book", version_key="1", occurrence=key),
            origin=path["origin"],
        )
        (directory / key).write_bytes(encode(cmd))
        (directory / (key + ".xls")).write_bytes(data)
    for p in directory.iterdir():
        p.chmod(0o444)
    os.environ["FS_INPUT"] = str(directory)
    os.environ["FS_ALLOWED_PATHS"] = json.dumps(allowed)
    fresh(PROJECT)
    try:
        output("up", "-d", "--wait")
        first = resume()
        second = snapshot(send("slot1"))
        direct = snapshot(
            json.loads(output("run", "--rm", "--no-deps", "client", "send", "/input/slot1.xls", "book"))["data"]["rev"]
        )
        check(len({json.loads(a)["rev"] for a in (first, second, direct)}) == 3, "merged rights")
        cell = read(first)
        check(
            cell["cell"] == "E2" and cell["cache"]["state"] == "present" and cell == read(second) == read(direct),
            "different XLS observations",
        )
        stored = json.loads(
            sql("""SELECT json_agg(json_build_object('occurrence',occurrence,
            'origin',origin) ORDER BY occurrence) FROM host_refs WHERE source='host'""")
        )
        check(stored == allowed, "origin rewritten")
        original = (directory / "slot1").read_bytes()
        bad = json.loads(original)
        bad["origin"][0]["ordinal"] = 0
        bad["delivery_key"] = "bad"
        (directory / "slot1").chmod(0o644)
        (directory / "slot1").write_bytes(encode(bad))
        send("slot1", denied=True)
        (directory / "slot1").write_bytes(original)
        parent = allowed[0]["origin"][1]
        output("exec", "-T", "policy", "/unidock", "revoke", f"host/bundle/{parent['id']}/{parent['version']}")
        check(app("reconcile")["epoch"] == 2, "barrier")
        read(first, denied=True)
        send("slot0", denied=True)
        check(read(second) == read(direct) == cell and send("slot1") == json.loads(second)["rev"], "sibling revoked")
        check(sql("SELECT count(*) FROM lib_revision") == "3" and app("ready")["calls"] == 0, "side effects")
        print("PASS", PROJECT, "direct + 2 ZIP paths, CRC, replay, restart, ordinal, revocation")
    finally:
        compose(PROJECT, "down", "-v")


if __name__ == "__main__":
    for key in ("FS_LOCAL", "FS_HOST", "FS_CLIENT_USER", "FS_RUNTIME"):
        os.environ.pop(key, None)
    private(RUNS)
    with Scratch() as tmp:
        run(Path(tmp))
