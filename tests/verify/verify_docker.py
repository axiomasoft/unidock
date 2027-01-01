#!/usr/bin/env python3
"""Verify the current build in disposable projects. Optionally compare an installed image tag."""

import json
import os
import secrets
import subprocess
import time
import zipfile
from pathlib import Path

from benchmarks.corpus import RUNS, private
from benchmarks.corpus.fixture import fixture
from ops.scratch import Scratch
from ops.volumes import IMAGE_TAG, IMAGES, ROOT, compose, digest, docker, fresh, images, restore, save, utility

if not __debug__:
    raise RuntimeError("run without -O")
os.chdir(ROOT)
project = "fstest" + secrets.token_hex(5)
clone = project + "copy"
upgrade = project + "upgrade"
host = project + "host"
for name in [project, clone, host, upgrade]:
    fresh(name)
for name in ["FS_LOCAL", "FS_HOST", "FS_CLIENT_USER", "FS_SENDER_USER", "FS_RUNTIME"]:
    os.environ.pop(name, None)
os.environ["FS_PROJECT"] = project
os.environ["FS_ALLOWED_PATHS"] = json.dumps(json.loads((ROOT / "deploy/demo-paths.json").read_text()))


def run(*args, fail=False, target=project):
    command = [
        "docker",
        "compose",
        "-p",
        target,
        "-f",
        "deploy/host.yaml" if target == host else "deploy/compose.yaml",
        *args,
    ]
    p = subprocess.run(command, capture_output=True, timeout=100, text=True)  # noqa: S603
    if bool(p.returncode) != fail:
        print(p.stderr, flush=True)
        raise RuntimeError(f"{target} {args[0]} unexpected exit {p.returncode}")
    return p.stdout.strip() or p.stderr.strip()


def app(*args, **kw):
    return run("exec", "-T", "app", "/unidock", *args, **kw)


def sql(statement):
    return run(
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


def send(op="send", file="book.xlsx", key="one", remote=False, user=None, fail=False):
    override = ["--user", user] if user else []
    output = run(
        "run",
        "--rm",
        "--no-deps",
        *override,
        "sender" if remote else "client",
        op,
        "/input/" + file,
        key,
        fail=fail,
        target=host if remote else project,
    )
    return json.loads(output) if output.startswith("{") else output


def snapshot(rev, expected="sealed"):
    for _ in range(240):
        s = json.loads(app("snapshot", rev))
        if s["state"] == expected:
            return s
        time.sleep(0.1)
    raise RuntimeError(s["state"])


def check_cell(address, target=project):
    cell = json.loads(app("read", address, target=target))
    assert cell["cache"]["lexeme"] == "600" and cell["formula"]["source"] == "D3*E3"
    result = json.loads(app("search", address, "600", target=target))
    assert result["hits"][0] == json.loads(address) and not result["gaps"]
    assert [(a["part"], a["ref"], a["selector"]["cell"]) for a in result["hits"]] == [
        ("sheet1", "row3", "F3"),
        ("sheet2", "sheet2-row3", "F3"),
        ("sheet2", "sheet2-row7", "F7"),
    ]


def interrupt(directory):
    # Long synthetic sheet. Kill only the parser in this test's PID namespace.
    with (
        zipfile.ZipFile(directory / "book.xlsx") as source,
        zipfile.ZipFile(directory / "fault.xlsx", "x", zipfile.ZIP_DEFLATED) as out,
    ):
        rows = "".join(f'<row r="{n}"><c r="A{n}"><v>{n}</v></c></row>' for n in range(1, 120001))
        for name in source.namelist():
            if name == "xl/worksheets/sheet1.xml":
                out.writestr(
                    name,
                    '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                    f"<sheetData>{rows}</sheetData></worksheet>",
                )
            else:
                out.writestr(name, source.read(name))
    (directory / "fault.xlsx").chmod(0o444)
    rev = send(file="fault.xlsx", key="fault")["data"]["rev"]
    count = f"SELECT count(*) FROM lib_snapshot JOIN lib_block USING(snap) WHERE rev='{rev}'"  # noqa: S608  # test SQL
    for _ in range(50):
        if int(sql(count)) > 0:
            break
    witness = f"SELECT eid FROM wrk_event WHERE rev='{rev}' AND kind='block.stored' AND n=0 AND part='sheet1'"  # noqa: S608
    eid = sql(witness)
    assert eid and 0 < int(sql(count)) < 938
    cid = run("ps", "-q", "app")
    docker(
        "run",
        "--rm",
        "--network",
        "none",
        "--pull=never",
        "--pid=container:" + cid,
        "--user",
        "33:33",
        "--cap-drop=ALL",
        "--read-only",
        "--entrypoint",
        "sh",
        IMAGES[1],
        "-ec",
        'for exe in /proc/[0-9]*/exe; do if [ "$(readlink "$exe")" = /reader-worker ]; then '
        'pid=${exe%/exe}; kill -KILL "${pid#/proc/}"; exit; fi; done; exit 1',
    )
    prefix = int(sql(count))
    assert 0 < prefix < 938
    started = time.monotonic()
    run("kill", "-s", "SIGKILL", "app")
    run("up", "-d", "--no-deps", "--wait", "app")
    sealed = snapshot(rev)
    duration = time.monotonic() - started
    assert not sealed["gaps"]
    addr = json.loads(app("snapshot", rev, "A120000", "sheet1"))["address"]
    assert json.loads(app("read", json.dumps(addr)))["cache"]["lexeme"] == "120000"
    assert sql(f"SELECT count(*) FROM lib_anchor WHERE snap='{addr['snap']}' AND part='sheet1'") == "120000"  # noqa: S608
    assert sql(witness) == eid
    assert int(sql(f"SELECT fence FROM wrk_job WHERE snap='{addr['snap']}' AND part='sheet1'")) >= 2  # noqa: S608
    total = int(sql(count))
    assert total == 938 + 9
    run("stop", "db")
    assert app("live") == "true"
    assert "database" in app("ready", fail=True)
    run("up", "-d", "--wait", "db")
    assert send(file="fault.xlsx", key="fault")["data"]["rev"] == rev
    assert snapshot(rev)["snap"] == addr["snap"]
    assert int(sql(count)) == total
    assert int(sql(f"SELECT count(*) FROM wrk_event WHERE rev='{rev}' AND kind='block.stored'")) == total  # noqa: S608
    assert sql(f"SELECT count(*) FROM wrk_event WHERE rev='{rev}' AND kind='head.promoted'") == "1"  # noqa: S608
    print(
        "SIGKILL worker, coordinator, DB outage, retained prefix",
        prefix,
        "same eid",
        "blocks",
        total,
        "anchors",
        120000,
        "recovery seconds",
        round(duration, 3),
    )


def transition(tag):
    """Check a prior operator-supplied build without requiring a catalog of old releases."""
    os.environ["FS_IMAGE_TAG"] = tag
    try:
        run("up", "-d", "--wait", target=upgrade)
        receipt = json.loads(
            run("run", "--rm", "--no-deps", "client", "send", "/input/book.xlsx", "first", target=upgrade)
        )["data"]
        for _ in range(60):
            old = json.loads(app("snapshot", receipt["rev"], "F3", "sheet1", target=upgrade))
            if old["state"] == "sealed":
                break
            time.sleep(0.1)
        plan = json.dumps(
            {
                "windows": [{"targets": [{"item": "F3", "address": old["address"]}], "context": [], "prior": []}],
                "default": "decimal",
            }
        )
        previous = json.loads(app("library", "local", "analyze", "before", plan, target=upgrade))["run"]
        original = json.loads(app("library", "local", "outcome", previous, target=upgrade))
        run("stop", "app", target=upgrade)
    finally:
        os.environ["FS_IMAGE_TAG"] = IMAGE_TAG
    run("up", "-d", "--wait", "db", "policy", target=upgrade)
    run("run", "--rm", "--no-deps", "init", "register", target=upgrade)
    run("up", "-d", "--wait", target=upgrade)
    opens = json.loads(app("ready", target=upgrade))["opens"]
    check_cell(json.dumps(old["address"]), target=upgrade)
    # Use the original D18 receipt and address from the previous release.
    request = dict(v=1, id="upgrade", op="host.read", payload=dict(receipt=receipt, query=dict(address=old["address"])))
    wire = compose(
        upgrade,
        "run",
        "--rm",
        "-T",
        "--no-deps",
        "client",
        "host-read",
        input=json.dumps(request),
        text=True,
        capture_output=True,
        timeout=45,
    )
    point = json.loads(wire.stdout)["data"]["item"]
    assert point["address"] == old["address"] and point["value"]["cache"]["lexeme"] == "600"
    current = json.loads(app("library", "local", "analyze", "after", plan, target=upgrade))["run"]
    stored = json.loads(app("library", "local", "outcome", current, target=upgrade))
    assert stored["windows"][0]["outcomes"][0]["proposal"]["decimal"] == "600"
    assert (original["scope"]["method"] != stored["scope"]["method"]) == (current != previous)
    assert original == json.loads(app("library", "local", "outcome", previous, target=upgrade))
    assert json.loads(app("ready", target=upgrade))["opens"] == opens
    print(tag, "->", IMAGE_TAG, "address and prior result preserved, method changed:", previous != current)


def library_check(address):
    def library(*args):
        return json.loads(app("library", "local", *args))

    before = json.loads(app("ready"))
    generation = library("index")["generation"]
    question = json.dumps({"term": "600"})
    literal = json.dumps({"term": "600", "mode": "literal", "limit": 1})
    page = library("lookup", literal)
    assert page["generation"] == generation and page["more"]
    assert library("lookup", literal, page["cursor"])["hits"] != page["hits"]
    scan = library("start", question)["scan"]
    assert library("next", scan, "1")["pending"] > 0
    done = library("next", scan, "64")
    assert done["closed"] and done["matches"] >= 3
    assert library("report", scan, "0")["pending"] == 0
    target = {"item": "F3", "address": json.loads(address)}
    plan = {"windows": [{"targets": [target], "context": [], "prior": []}], "default": "decimal"}
    result = library("analyze", "replay6", json.dumps(plan))["run"]
    assert library("outcome", result)["windows"][0]["outcomes"][0]["proposal"]["decimal"] == "600"
    plan["rules"] = {"formula": "review", "grid": "decimal"}
    routed = library("analyze", "review-formula", json.dumps(plan))["run"]
    assert routed != result
    decision = library("outcome", routed)
    assert decision["state"] == "partial"
    assert decision["windows"][0]["observations"]["F3"]["selection"] == "formula"
    assert decision["windows"][0]["outcomes"][0]["reason"] == "review_required"
    assert library("analyze", "review-formula", json.dumps(plan))["run"] == routed
    # Switching the host generation must preserve the separate local scope.
    json.loads(app("library", "host", "index"))
    assert library("lookup", literal)["found"] == 1
    assert "Stale" in app("library", "local", "lookup", literal, page["cursor"], fail=True)
    assert "Stale" in app("library", "host", "report", scan, "0", fail=True)
    assert before == json.loads(app("ready"))
    print("G10 operator", generation, done, "F3 decimal, no calls or opens")


def resize_pools():
    def register(local, host, *, fail=False):
        settings = json.dumps(dict(local_capacity_bytes=local, host_capacity_bytes=host))
        return run("run", "--rm", "--no-deps", "-e", "FS_RUNTIME=" + settings, "init", "register", fail=fail)

    run("stop", "app")
    before = sql("SELECT pool,capacity FROM lib_resource_pool ORDER BY pool")
    assert "Limit" in register(32 << 20, 1, fail=True)
    assert sql("SELECT pool,capacity FROM lib_resource_pool ORDER BY pool") == before
    register(32 << 20, 8 << 20)
    run("up", "-d", "--wait", "--no-deps", "app")
    usage = json.loads(app("storage"))
    assert {row["pool"]: row["capacity"] for row in usage["pools"]} == {"local": 32 << 20, "host": 8 << 20}
    print("storage totals, quota rollback and offline resize verified")


def test(root):
    directory = root / "input"
    directory.mkdir()
    directory.chmod(0o755)
    fixture(directory)
    os.environ["FS_INPUT"] = str(directory)
    print("project", project, "images", images())
    run("up", "-d", "--wait", "db", "policy")
    send(fail=True)
    run("up", "-d", "--wait", "--wait-timeout", "45")
    before = json.loads(app("ready"))
    again = json.loads(run("run", "--rm", "--no-deps", "init"))
    assert not again["fresh"] and again["space"] == before["space"]
    assert sql("SELECT count(*) FROM lib_gate") == "1"
    manifest = (ROOT / "migrations/pg19/SHA256SUMS").read_text().splitlines()
    assert sql("SELECT sha FROM install.history ORDER BY version").splitlines() == [
        line.split()[0] for line in manifest
    ]
    assert json.loads(app("settings"))["postgres"]["statement_ms"] == 5000
    custom = run("exec", "-T", "-e", 'FS_RUNTIME={"reader_attempts":1}', "app", "/unidock", "settings")
    assert json.loads(custom)["reader_attempts"] == 1
    assert "configuration" in run(
        "exec", "-T", "-e", 'FS_RUNTIME={"reader_attempts":0}', "app", "/unidock", "ready", fail=True
    )
    assert sql("SELECT current_setting('listen_addresses')='' AND current_setting('server_encoding')='UTF8'") == "t"
    assert "writer" in run("run", "--rm", "--no-deps", "init", "serve", fail=True)
    sql("UPDATE install.history SET sha='broken' WHERE version=1")
    assert "migrations" in app("ready", fail=True)
    checksum = manifest[0].split()[0]
    sql(f"UPDATE install.history SET sha='{checksum}' WHERE version=1")  # noqa: S608  # verify script SQL
    assert json.loads(app("ready")) == before
    print(f"one writer, migrations={len(manifest)}, SHA mismatch blocked, no TCP, init", again)
    # Persist the typed outbox before sending. Neither sender needs the
    # original for host.status, even if its own receipt has been lost.
    book = directory / "book.xlsx"
    expected_paths = []
    for remote in (False, True):
        owner = "host" if remote else "local"
        path = (
            json.loads((ROOT / "deploy/demo-paths.json").read_text())[0]
            if remote
            else {"occurrence": "direct", "origin": []}
        )
        link = {"kind": "document", "object_key": "one", "version_key": "1", "occurrence": path["occurrence"]}
        command = dict(
            v=1,
            delivery_key="one",
            external=link,
            origin=path["origin"],
            acl="acl",
            version_no=1,
            bytes=book.stat().st_size,
            sha=digest(book),
        )
        outbox = directory / owner
        outbox.write_text(json.dumps(command))
        outbox.chmod(0o444)
        expected_paths.append([owner, *link.values(), command["origin"], command["sha"]])
    started = time.monotonic()
    assert send("lose", key="@/input/local")["retry"] == "lookup"
    direct = send("status", file="absent", key="@/input/local")["data"]
    print("local outbox+recovery seconds", round(time.monotonic() - started, 3))
    s = snapshot(direct["rev"])
    assert direct["state"] == "accepted" and s["doc"] == direct["doc"]
    assert s["gaps"] == []
    assert "address" not in s
    address = json.dumps(json.loads(app("snapshot", direct["rev"], "F3", "sheet1"))["address"])
    for key, expected in [("D3", "5"), ("E3", "120")]:
        loc = json.loads(app("snapshot", direct["rev"], key, "sheet1"))["address"]
        assert json.loads(app("read", json.dumps(loc)))["cache"]["lexeme"] == expected
    check_cell(address)
    second = json.loads(app("snapshot", direct["rev"], "F3", "sheet2"))["address"]
    assert second["part"] == "sheet2" and second["ref"] == "sheet2-row3"
    assert json.loads(app("read", json.dumps(second)))["cache"]["lexeme"] == "600"
    print("D3=5 E3=120 F3=D3*E3 cache=600", json.dumps(s))
    before = json.loads(app("ready"))
    directory.rename(root / "detached")
    del os.environ["FS_INPUT"]
    run("up", "-d", "--force-recreate", "--wait", "--wait-timeout", "45")
    check_cell(address)
    assert before == json.loads(app("ready")) and before["opens"] == 2 and before["calls"] == 0
    print("recreated, inputs detached, search=3", before)
    (root / "detached").rename(directory)
    os.environ["FS_INPUT"] = str(directory)
    assert "BadSchema" in send("status", remote=True, fail=True)
    assert send("status", key="@/input/host", remote=True)["data"]["state"] == "absent"
    started = time.monotonic()
    assert send("lose", key="@/input/host", remote=True)["retry"] == "lookup"
    receipt = send("status", file="absent", key="@/input/host", remote=True)["data"]
    rows = json.loads(
        sql("""SELECT jsonb_agg(jsonb_build_array(source,kind,object_key,
        version_key,occurrence,origin,encode(sha,'hex')) ORDER BY source)
        FROM host_refs JOIN lib_revision USING(rev,doc)""")
    )
    assert rows == sorted(expected_paths)
    print(
        "Host outbox+recovery seconds",
        round(time.monotonic() - started, 3),
        "two typed paths matched, outbox bytes",
        sum((directory / k).stat().st_size for k in ("local", "host")),
    )
    assert receipt == send(key="@/input/host", remote=True)["data"] and receipt["rev"] != direct["rev"]
    assert sql("SELECT count(*) FROM lib_acquisition WHERE source='host'") == "1"
    assert sql("SELECT count(*) FROM host_refs WHERE source='host'") == "1"
    snapshot(receipt["rev"])
    slot = json.dumps(json.loads(app("snapshot", receipt["rev"], "F3", "sheet1"))["address"])
    check_cell(slot)
    assert json.loads(app("ready"))["replays"] == 1
    print("second project", host, "lost reply, status=replay", receipt)
    send(user="11099:33", fail=True)
    send(user="11001:77", fail=True)
    (directory / "bad").write_bytes(b"\x00not text")
    (directory / "bad").chmod(0o444)
    assert send(file="bad", key="bad", fail=True)["error"] == "unsupported"
    assert sql("SELECT count(*) FROM lib_allocation WHERE released_by IS NULL") == "2"
    sql("UPDATE lib_resource_pool SET capacity=allocated WHERE pool='local'")
    assert send(key="over", fail=True)["error"] == "Limit"
    sql("UPDATE lib_resource_pool SET capacity=16777216 WHERE pool='local'")
    assert sql("SELECT count(*) FROM lib_acquisition") == "2"
    assert "worker" in run(
        "run", "--rm", "--no-deps", "-v", f"{directory}/bad:/reader-worker:ro", "init", "read", address, fail=True
    )
    print("foreign UID/GID, unsupported, quota, worker substitution rejected")
    xml = b'\xef\xbb\xbf<doc xmlns:a="alpha" xmlns:b="beta"><a:x>first</a:x><b:x>next</b:x></doc>'
    (directory / "text.xml").write_bytes(xml)
    (directory / "text.xml").chmod(0o444)
    text = send(file="text.xml", key="text")["data"]["rev"]
    doc = snapshot(text)
    assert not doc["gaps"]
    before = json.loads(app("ready"))["opens"]
    for row, ns in enumerate(["alpha", "beta"], 1):
        item = json.loads(app("record", text, doc["snap"], "part1", str(row)))
        record, addr = item["record"], item["address"]
        assert record["namespaces"] == ["", ns]
        start, end = record["range"]
        assert xml[start:end] == [b"<a:x>first</a:x>", b"<b:x>next</b:x>"][row - 1]
        assert json.loads(app("read", json.dumps(addr))) == record
        addr["selector"]["path"] = ["3"]
        app("read", json.dumps(addr), fail=True)
    assert json.loads(app("ready"))["opens"] == before
    usage = json.loads(app("storage"))
    assert usage["schema"] == "storage/1" and usage["originals"]["held"] == 3
    assert {layer["format"] for layer in usage["layers"]} >= {"xlsx", "xml"}
    assert sum(layer["blocks"] for layer in usage["layers"]) == int(sql("SELECT count(*) FROM lib_block"))
    assert sum(layer["stored_bytes"] for layer in usage["layers"]) == int(
        sql("SELECT sum(octet_length(body)) FROM lib_block")
    )
    assert sum(pool["allocated"] for pool in usage["pools"]) == usage["originals"]["held_bytes"]
    assert {row["name"] for row in usage["relations"]} == {"block", "anchor", "search_entry"}
    library_check(address)
    resize_pools()
    print("sheet2 and XML records, BOM, namespace and physical ranges verified")
    interrupt(directory)
    started = time.monotonic()
    json.loads(app("library", "local", "index"))
    print("large generation", round(time.monotonic() - started, 3))
    term = json.dumps({"mode": "literal", "limit": 1, "term": "120000"})
    hit = json.loads(app("library", "local", "lookup", term))
    assert hit["found"] == 1
    assert hit["hits"][0]["mapping"]["ranges"][0]["address"]["selector"]["cell"] == "A120000"
    scan = json.loads(app("library", "local", "start", json.dumps({"term": "120000"})))["scan"]
    for _ in range(10):
        done = json.loads(app("library", "local", "next", scan, "16"))
        if done["closed"]:
            break
    assert done["closed"] and done["matches"] == 1
    print("large scan", done)
    old = utility(project, "journal", "cat", "/store/denials", capture_output=True).stdout
    assert old == b""
    run("exec", "-T", "policy", "/unidock", "revoke", fail=True)
    run("exec", "-T", "policy", "/unidock", "revoke", "host/document/17/51")
    assert "journal" in app("read", slot, fail=True)
    assert json.loads(app("reconcile"))["epoch"] == 2
    assert "Denied" in app("read", slot, fail=True)
    assert send("status", key="@/input/host", remote=True, fail=True)["error"] == "Denied"
    run("stop", "policy")
    assert "policy" in app("read", address, fail=True)
    for remote in (False, True):
        send("status", key="@/input/host" if remote else "@/input/local", remote=remote, fail=True)
    assert app("live") == "true"
    run("up", "-d", "--wait", "policy")
    check_cell(address)
    assert "Denied" in app("search", slot, "600", fail=True)
    print("ancestor denied, policy stopped/restarted, live, barrier epoch 2, direct allowed")
    save(project, root / "backup")
    restore(clone, root / "backup")
    # Only the disposable restore is modified. Same mount, permissions and files,
    # except for the actual pre-revocation content of the denial log.
    utility(clone, "journal", "sh", "-ec", "cat >/store/denials", write=True, input=old)
    assert "journal" in app("read", address, fail=True, target=clone)
    assert "journal" in app("ready", fail=True, target=clone)
    assert json.loads(app("reconcile", target=clone))["epoch"] == 2
    assert sql("SELECT count(*) FROM wrk_event WHERE kind='revision.revoked'") == "1"
    for target in [clone, project]:
        check_cell(address, target)
        assert "Denied" in app("read", slot, fail=True, target=target)
        assert app("verify-store", target=target) == "true"
        assert json.loads(app("ready", target=target))["epoch"] == 2
    print("restore", clone, "SHA/bytes, same address, stale journal closed, revocation retained, source online")
    # Damage a disposable restored copy only. Its size, filename and mode are unchanged.
    obj = run(
        "exec",
        "-T",
        "db",
        "psql",
        "-XAtq",
        "-U",
        "postgres",
        "-d",
        "fs",
        "-c",
        "SELECT object_id FROM fs.lib_replica WHERE state='held' LIMIT 1",
        target=clone,
    )
    utility(
        clone,
        "originals",
        "sh",
        "-ec",
        'cp "/store/$1" /store/repair; chmod 600 "/store/$1"; printf X | dd of="/store/$1" bs=1 count=1 conv=notrunc; chmod 400 "/store/$1"',
        "corrupt",
        obj,
        write=True,
    )
    assert "originals" in app("verify-store", fail=True, target=clone)
    assert json.loads(app("ready", target=clone))["lost"] == 1
    assert "originals" in app("verify-store", fail=True, target=clone)
    check_cell(address, target=clone)
    assert json.loads(app("restore-replica", target=clone))["lost"] == [obj]
    assert "originals" in app("restore-replica", obj, target=clone, fail=True)
    utility(clone, "originals", "mv", "/store/repair", "/store/" + obj, write=True)
    assert "originals" in app("verify-store", fail=True, target=clone)
    assert json.loads(app("restore-replica", obj, target=clone))["restored"] == obj
    assert app("verify-store", target=clone) == "true"
    run("stop", "app", target=clone)
    run("run", "--rm", "--no-deps", "init", "register", target=clone)
    run("up", "-d", "--wait", "--no-deps", "app", target=clone)
    assert json.loads(app("ready", target=clone))["lost"] == 0
    check_cell(address, target=clone)
    assert "Denied" in app("read", slot, fail=True, target=clone)
    print("same-size corruption isolated, replica restored, register and revocation checked")
    if tag := os.environ.get("FS_UPGRADE_FROM"):
        transition(tag)
    print("PASS", project)


private(RUNS)
with Scratch() as tmp:
    try:
        test(Path(tmp))
    finally:
        for name in [upgrade, clone, project]:
            compose(name, "logs", "--tail", "6", "app", "init")
            compose(name, "down", "-v")
