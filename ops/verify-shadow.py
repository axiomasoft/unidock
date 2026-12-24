"""Operator of disposable synthetic D18 installations. No existing project argument."""

import json
import os
import runpy
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from authority import barrier
from corpus_run import PROJECT
from storage_history import capacity
from volumes import (
    compose,
    fresh,
    images,
    utility,
)

from corpus import ROOT, RUNS, check, private

sys.path.insert(0, str(ROOT))
from adapters.wire import encode, sha
from ops.migration.recovery import Witness, durable, unavailable
from ops.shadow.backup import freeze, unpack_volumes, validate_backup
from ops.shadow.evidence import (
    BASE,
    book,
    command,
    inventory,
    request,
    verify,
    verify_rows,
)
from ops.shadow.ledger import apply, balance, deliveries, reconcile_catalog, setup, sql

BRIDGE = runpy.run_path(str(ROOT / "ops/verify-host-read.py"))
HOST, read, page = (BRIDGE[k] for k in ("HOST", "read", "page"))
SECOND, NEXT, BACK = (PROJECT + suffix for suffix in ("compare", "next", "back"))
PROJECTS = (PROJECT, SECOND, NEXT, BACK)


def run(project, *args):
    try:
        return compose(project, *args, capture_output=True, timeout=90).stdout
    except subprocess.CalledProcessError as exc:
        print(exc.stderr[-500:])
        raise


def service(project, *args, name="app"):
    return json.loads(run(project, "exec", "-T", name, "/fasynthes", *args))


def publish(folder, key):
    for name, raw in ((key, encode(command(key))), (key + ".xlsx", book(key))):
        durable(folder / name, raw)
        (folder / name).chmod(0o444)


def inputs(root):
    folder = root / "host"
    folder.mkdir()
    folder.chmod(0o755)
    paths = []
    for key, row in inventory().items():
        if row["lifecycle"] == "held":
            paths.append({"occurrence": key, "origin": row["origin"]})
            if row["cut"] == 1:
                publish(folder, key)
    os.environ.update(FS_INPUT=str(folder), FS_ALLOWED_PATHS=json.dumps(paths))


def send(project, key, op, *, denied=False):
    path = "/input/" + key + ".xlsx" if op != "status" else "/absent"
    try:
        reply = compose(
            project,
            "run",
            "--rm",
            "--no-deps",
            "--user",
            HOST,
            "client",
            op,
            path,
            "@/input/" + key,
            capture_output=True,
            timeout=45,
        )
    except subprocess.CalledProcessError as exc:
        if not denied or exc.returncode != 2:
            print(exc.stderr[-300:])
            raise
        response = json.loads(exc.stdout)
        check(response["error"] == "Denied" and response["data"] is None, "status disclosure")
        return
    check(not denied, "revoked path accepted")
    response = json.loads(reply.stdout)
    return response if op == "lose" else response["data"]


def receipt(row):
    return {
        "state": "accepted",
        "doc": row["doc"],
        "rev": row["rev"],
        "request_sha": row["request_sha"],
        "replica_alive": True,
    }


def observe(project, key, received):
    check(
        received["state"] == "accepted"
        and received["replica_alive"]
        and received["request_sha"] == request(key),
        "receipt",
    )
    for _ in range(24):
        data = read(HOST, received, page(), project=project)
        if data["state"] != "pending":
            break
        time.sleep(0.1)
    check(
        data["state"] == "page"
        and data["next"] is None
        and data["part"]["blocks"] == 1
        and data["rev"] == received["rev"],
        "unsealed",
    )
    (record,) = data["items"]
    addr = dict(record["address"], selector={"cell": "A1"})
    item = read(HOST, received, {"address": addr}, project=project)["item"]
    check(item == {"address": addr, "value": record["value"]["cells"]["A1"]}, "exact read")
    return dict(
        doc=received["doc"],
        rev=received["rev"],
        request_sha=received["request_sha"],
        receipt_sha=sha(received),
        input_sha=sha(inventory()[key]),
        address=addr,
        observation=sha(record["value"]),
        value=item["value"]["cache"]["lexeme"],
        part=data["part"]["state"],
        **{k: data[k] for k in ("reader", "space", "snap", "inventory", "expected")},
    )


def import_cut(project, root):
    rows, missing = {}, {}
    for key, row in inventory().items():
        if row["cut"] != 1:
            continue
        if not (root / "host" / (key + ".xlsx")).is_file():
            check(row["bytes"] is None and row["sha"] is None, "missing held version")
            missing[key] = row["reason"]
            continue
        check(send(project, key, "status") == {"state": "absent"}, "already present")
        if key == "left":
            lost = send(project, key, "lose")["retry"]
            check(lost == "lookup", "loss")
            received = send(project, key, "status")
        else:
            received = send(project, key, "send")
        durable(root / (project + "-" + key), encode(received))
        rows[key] = observe(project, key, received)
    verify_rows(rows, BASE)
    reconcile_catalog(project, rows)
    before = service(project, "ready")
    for key, row in rows.items():
        previous = json.loads((root / (project + "-" + key)).read_bytes())
        check(send(project, key, "send") == previous == receipt(row), "changed receipt")
        check(observe(project, key, previous) == row, "changed observation")
    after = service(project, "ready")
    check(before["opens"] == after["opens"] and not after["calls"], "repeated work")
    reconcile_catalog(project, rows)
    return {
        "rows": rows,
        "missing": missing,
        "lost": lost,
        "replays": after["replays"] - before["replays"],
        "acquisitions": int(sql(project, "SELECT count(*) FROM acquisition")),
    }


def deliver(project, rows, *, retry=False):
    proof = None
    for d in deliveries(project):
        if d["ack"]:
            continue
        row = next(r for r in rows.values() if r["rev"] == d["rev"])
        with barrier(project) as lock:
            if d["kind"] == "head.promoted":
                item = read(HOST, receipt(row), {"address": row["address"]}, project=project)["item"]
                check(
                    item["address"] == row["address"] and item["value"]["cache"]["lexeme"] == row["value"],
                    "recipient access",
                )
            if retry:
                apply(project, SECOND, d, row, lose=True)
                pending = [x for x in deliveries(project) if x == d]
                check(
                    len(pending) == 1
                    and sql(
                        SECOND,
                        "SELECT count(*) FROM sink.effect WHERE eid=:'eid'",
                        d["consumer"],
                        eid=d["eid"],
                    )
                    == "1",
                    "lost ACK",
                )
            apply(project, SECOND, d, row)
            if retry:
                apply(project, SECOND, d, row)
                count = int(
                    sql(
                        SECOND,
                        "SELECT count(*) FROM sink.effect WHERE eid=:'eid'",
                        d["consumer"],
                        eid=d["eid"],
                    )
                )
                check(count == 1, "duplicate effect")
                proof = {
                    "lost": 1,
                    "pending": len(pending),
                    "duplicate_effects": count - 1,
                    "repeated_ack": True,
                }
                retry = False
            check(lock.poll() is None, "lost barrier")
    return proof


def exclusive(writer=None):
    for target in PROJECTS:
        running = run(target, "ps", "-q", "app").strip()
        check(bool(running) == (target == writer), "writer fence")


def blocked_init(project, reason, operation="verify-store"):
    try:
        compose(project, "run", "--rm", "--no-deps", "init", operation, capture_output=True, timeout=30)
    except subprocess.CalledProcessError as exc:
        check(b"Error: " + reason in exc.stderr, f"unexpected refusal {exc.stderr[-250:]!r}")
        return
    raise AssertionError("unexpected success: " + operation)


def checkpoint(witness, manifest, cut, rows):
    payload = {"scope": witness.space, "manifest": manifest, "cut": cut, "rows": rows}
    latest = witness.verify()[-1]
    check(latest["kind"] == "freeze" and latest["payload_sha"] == sha(payload), "obsolete cut")


def faults(witness, root, path, cut, rows):
    earlier = root / "cut1"
    prior = json.loads((root / "old-cut").read_bytes())
    unavailable(
        "obsolete cut",
        lambda: checkpoint(witness, validate_backup(earlier), prior, {k: rows[k] for k in BASE}),
    )
    mixed = root / "mixed"
    mixed.mkdir()
    for file in path.iterdir():
        source = earlier / file.name if file.name == "originals.tar" else file
        os.link(source, mixed / file.name)
    unavailable("backup checksum", lambda: validate_backup(mixed))
    # Replace the hard link atomically. Never change the actual backup manifest.
    manifest = json.loads((mixed / "manifest.json").read_bytes())
    manifest["sums"]["originals"] = validate_backup(earlier)["sums"]["originals"]
    durable(root / "substitute", encode(manifest))
    (root / "substitute").replace(mixed / "manifest.json")
    unavailable("obsolete cut", lambda: checkpoint(witness, validate_backup(mixed), cut, rows))
    held = root / "held"
    witness.path.rename(held)
    try:
        unavailable("journal unavailable", lambda: checkpoint(witness, validate_backup(path), cut, rows))
        durable(witness.path, (root / "old-log").read_bytes())
        unavailable("stale journal", lambda: checkpoint(witness, validate_backup(path), cut, rows))
    finally:
        held.replace(witness.path)
    exclusive()
    return ["old_cut", "mixed_originals", "mixed_manifest", "missing_witness", "short_witness"]


def verify_host(root, rows):
    # No fallback to a different version of the same bytes.
    folder = root / "host"
    expected = {name for key in rows for name in (key, key + ".xlsx")}
    check({path.name for path in folder.iterdir()} == expected, "host cut")
    for key, row in rows.items():
        check(
            (folder / key).read_bytes() == encode(command(key))
            and (folder / (key + ".xlsx")).read_bytes() == book(key),
            "outbox mismatch",
        )
        check((root / (PROJECT + "-" + key)).read_bytes() == encode(receipt(row)), "host receipt")


def transfer(root, source, target, rows, cut, witness, blocked):
    start = time.monotonic()
    epoch = cut["epoch"]
    next_epoch = epoch + 1
    path = root / f"cut{epoch}"
    verify_host(root, rows)
    exclusive(source)
    blocked_init(source, b"writer", "serve")
    freeze(source, path)
    exclusive()
    read(HOST, receipt(rows["right"]), page(), project=source, error="offline")
    manifest = validate_backup(path)
    witness.append(
        "freeze", source, {"scope": witness.space, "manifest": manifest, "cut": cut, "rows": rows}, epoch
    )
    if target == NEXT:
        durable(root / "old-log", witness.path.read_bytes())
        durable(root / "old-cut", encode(cut))
    else:
        blocked.extend(faults(witness, root, path, cut, rows))
    unpack_volumes(target, path, lambda restored: checkpoint(witness, restored, cut, rows))
    run(target, "up", "-d", "--wait", "db", "policy")
    check(balance(target, SECOND, rows, epoch) == cut, "restored projection")
    check(json.loads(run(target, "run", "--rm", "--no-deps", "init", "verify-store")), "store")
    # The new policy authority is the only one running. In this closed domain
    # the first fence concerns a missing object, the second an accepted parent.
    path_key = "missing" if target == NEXT else "left"
    denial = "host/bundle/" + path_key + "/a"
    check(service(target, "revoke", denial, name="policy")["epoch"] == next_epoch, "revocation")
    if target == BACK:
        # Quarantine the file, leaving the authority identity in place.
        utility(target, "authority", "mv", "/store/denials", "/store/held", write=True)
        try:
            blocked_init(target, b"policy")
            blocked.append("missing_authority")
        finally:
            utility(target, "authority", "mv", "/store/held", "/store/denials", write=True)
    blocked_init(target, b"journal")
    exclusive()
    for row in rows.values():
        read(HOST, receipt(row), {"address": row["address"]}, project=target, error="offline")
    if target == BACK:
        blocked.append("lag")
    check(
        json.loads(run(target, "run", "--rm", "--no-deps", "init", "reconcile"))["epoch"] == next_epoch,
        "reconcile",
    )
    if target == BACK:
        deliver(target, rows)
    current = balance(target, SECOND, rows, next_epoch)
    check(json.loads(run(target, "run", "--rm", "--no-deps", "init", "verify-store")), "store after ban")
    checkpoint(witness, validate_backup(path), cut, rows)
    verify_host(root, rows)
    exclusive()
    witness.append("writer", target, {"scope": witness.space, "cut": current, "ban": denial}, next_epoch)
    run(target, "up", "-d", "--wait")
    exclusive(target)
    check(service(target, "ready")["epoch"] == next_epoch, "writer epoch")
    return {
        "bytes": sum(p.stat().st_size for p in path.iterdir()),
        "manifest": manifest,
        "opening": current,
        "offline_reads": len(rows),
        "second_writer": "writer",
        "elapsed_ms": round((time.monotonic() - start) * 1000),
        "ban": denial,
    }


def replay(project, rows):
    results = {}
    for key, row in rows.items():
        saved = receipt(row)
        check(send(project, key, "status") == saved, "status changed")
        check(
            read(HOST, saved, {"address": row["address"]}, project=project)["item"]["address"]
            == row["address"],
            "old address",
        )
        results[key] = observe(project, key, saved)
        check(results[key] == row, "changed result")
    return results


def denied(project, row):
    checks = []
    for op in ("status", "send"):
        send(project, "left", op, denied=True)
        checks.append(op)
    for query in (page(), {"address": row["address"]}):
        read(HOST, receipt(row), query, project=project, error="Denied")
        checks.extend(query)
    return checks


def exercise(root):
    run(SECOND, "up", "-d", "--wait")
    other = import_cut(SECOND, root)
    run(SECOND, "stop", "app", "policy")
    print("comparison", SECOND)
    run(PROJECT, "up", "-d", "--wait")
    setup(PROJECT, SECOND)
    initial = import_cut(PROJECT, root)
    check(initial["replays"] == other["replays"] == 2, "incomplete replay")
    rows = initial["rows"]
    retry = deliver(PROJECT, rows, retry=True)
    first = balance(PROJECT, SECOND, rows, 1)
    print("first", first)
    witness = Witness(root / "log", root / "heads", rows["left"]["space"])
    blocked = []
    forward = transfer(root, PROJECT, NEXT, rows, first, witness, blocked)
    restored = replay(NEXT, rows)
    publish(root / "host", "delta")
    received = send(NEXT, "delta", "send")
    durable(root / (PROJECT + "-delta"), encode(received))
    delta = observe(NEXT, "delta", received)
    combined = dict(rows, delta=delta)
    deliver(NEXT, combined)
    second = balance(NEXT, SECOND, combined, 2)
    print("second", second)
    reverse = transfer(root, NEXT, BACK, combined, second, witness, blocked)
    refusals = denied(BACK, rows["left"])
    returned = replay(BACK, {"right": rows["right"], "delta": delta})
    last = balance(BACK, SECOND, combined, 3)
    print("last", last)
    history = witness.verify()
    check([r["key"] for r in history] == [PROJECT, NEXT, NEXT, BACK], "writer history")
    cuts = [
        dict(cut, writer=entry["writer_generation"])
        for cut, entry in zip((first, second, last), (history[0], history[1], history[3]))
    ]
    protocol = json.loads((ROOT / "tools/eval/protocol.json").read_bytes())
    return {
        "protocol": "shadow/15",
        "projects": list(PROJECTS),
        "images": images(),
        "inventory": inventory(),
        "imports": [initial, other],
        "retry": retry,
        "cuts": cuts,
        "copies": [forward, reverse],
        "restored": restored,
        "delta": delta,
        "blocked": blocked,
        "denied": refusals,
        "returned": returned,
        "witness": history,
        "release": False,
        "false_confirmations": last["confirmations"],
        "d15": {"missing": protocol["strata"], "labels": 0, "arbitrations": 0},
    }


if __name__ == "__main__":
    os.umask(0o077)
    for key in ("FS_LOCAL", "FS_HOST", "FS_CLIENT_USER", "FS_RUNTIME"):
        os.environ.pop(key, None)
    private(RUNS)
    capacity()
    with tempfile.TemporaryDirectory(dir=RUNS) as tmp:
        root = Path(tmp)
        inputs(root)
        for project in PROJECTS:
            fresh(project)
        try:
            report = exercise(root)
            path = RUNS / (PROJECT + "-shadow.json")
            durable(path, json.dumps(report, indent=2).encode() + b"\n")
            verify(report)
            print("PASS", path, sha(path.read_bytes()))
        finally:
            for project in reversed(PROJECTS):
                compose(project, "down", "-v", capture_output=True)
