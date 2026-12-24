"""Disposable D18 installation. Only the test supervisor can inspect storage."""
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import time
import zipfile

import jsonschema

from ops.scratch import Scratch
from benchmarks.corpus import ROOT, RUNS, check, encode, prepare, private, sha
from benchmarks.corpus_run import PROJECT, app, output, sql
from ops.volumes import IMAGES, compose, fresh

LOCAL, HOST = "11001:33", "11002:33"
WIRE = jsonschema.Draft202012Validator(json.loads((ROOT / "adapters/host/host-read.json").read_bytes()))
ADDRESS = jsonschema.Draft202012Validator(json.loads((ROOT / "schemas/v1/address.json").read_bytes()))


def read(user, receipt, query, *, error=None, lose=False, change=None, project=PROJECT):
    request = dict(v=1, op="host.read", id="read", payload=dict(receipt=receipt, query=query))
    raw = encode(request)
    if change:
        raw = change(raw)
    if error != "BadSchema":
        WIRE.validate(request)
    # A separate process for every request. Only the read-only socket directory
    # crosses the boundary. No sender input, private volumes or docker.sock.
    proc = subprocess.run(["docker", "run", "--rm", "-i", "--network", "none", "--pull=never",
                           "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                           "--user", user, "-v", project + "_ipc:/ipc:ro", IMAGES[0],
                           "lose-read" if lose else "host-read"], input=raw, capture_output=True, timeout=45)
    if error is None and proc.returncode != 0:
        if not proc.stdout:
            raise ValueError("authority_unavailable")
        denied = json.loads(proc.stdout)
        WIRE.validate(denied)
        if proc.returncode == 2 and denied["error"] == "Denied" and denied["data"] is None:
            raise ValueError("source_denied")
    if error == "offline":
        check(proc.returncode != 0 and not proc.stdout, "data during lag")
        return
    check(proc.returncode == (2 if error else 0), f"client exit {proc.returncode} {proc.stderr[:80]!r}")
    reply = json.loads(proc.stdout)
    if lose:
        check(reply == {"state": "unknown"}, "no lost read")
        return
    WIRE.validate(reply)
    check(reply["error"] == error and (reply["data"] is None) == bool(error), "unexpected disclosure")
    if not error:
        check(reply["id"] == "read", "correlation")
    return reply["data"]


def page(after=None, limit=128):
    return {"page": dict(after=after, limit=limit)}


def first(user, receipt):
    for _ in range(24):
        data = read(user, receipt, page())
        if data["state"] == "page":
            return data
        check(data == {"state": "pending"}, "unexpected snapshot state")
        time.sleep(.1)
    raise TimeoutError("no page")


def stored(receipt):
    # Independent reference, never sent to either client.
    rev = receipt["rev"]
    return json.loads(sql(f"""SELECT json_agg(json_build_array(part,convert_from(body,'utf8')::json)
                  ORDER BY ordinal,n) FROM head JOIN part USING(snap) JOIN block USING(snap,part)
                  WHERE rev='{rev}'"""))


def walk(user, receipt, limit):
    rows, parts, addresses = [], [], set()
    after = None
    for i in range(100):
        data = read(user, receipt, page(after, limit))
        part = data["part"]
        if len(parts) == part["ordinal"]:
            parts.append(part)
        check(parts[-1] == part and len(data["items"]) <= limit, "part order or page bound")
        for item in data["items"]:
            addr = item["address"]
            ADDRESS.validate(addr)
            check(addr["part"] == part["id"] and addr["rev"] == receipt["rev"]
                  and addr["snap"] == data["snap"] and encode(addr) not in addresses, "wrong address")
            addresses.add(encode(addr))
            rows.append((addr["part"], item["value"]))
        after = data["next"]
        if after is None:
            break
    else:
        raise TimeoutError("cursor loop")
    expected = [(part, r) for part, b in stored(receipt) for r in b.get("records", [b])]
    check(rows == expected and len(parts) == data["expected"] == 3, "coverage")
    check(all(p["format"] == "xls" and isinstance(p["date1904"], bool) for p in parts), "calendar")
    check([p["state"] for p in parts] == ["gap", "empty", "empty"]
          and [p["reason"] for p in parts] == ["biff_formula_projection", "verified_empty", "verified_empty"],
          "gap or empty")
    return dict(pages=i+1, records=len(rows), parts=len(parts))


def counts():
    return (sql("SELECT " + ",".join(f"(SELECT count(*) FROM {table})" for table in
                ("acquisition", "snapshot", "block", "job", "run", "event"))),
            app("ready")["opens"], app("ready")["calls"])


def oversized(path):
    value = "Я" * 550000
    with zipfile.ZipFile(prepare() / "common/MIX-XLSX-001.xlsx") as source, zipfile.ZipFile(
            path, "x", zipfile.ZIP_DEFLATED) as out:
        for name in source.namelist():
            if name == "xl/worksheets/sheet1.xml":
                out.writestr(name, '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                             f'<sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>{value}</t></is></c>'
                             '</row></sheetData></worksheet>')
            else:
                out.writestr(name, source.read(name))
    path.chmod(0o444)
    receipt = json.loads(output("run", "--rm", "--no-deps", "client", "send",
                                "/input/big.xlsx", "big"))["data"]
    data = first(LOCAL, receipt)
    item = data["items"][0]
    check(item["address"]["selector"]["kind"] == "segment", "expected segmentation")
    check(read(LOCAL, receipt, {"address": item["address"]})["item"] == item, "segment read")
    # Independently reassemble the same row through pages and through the
    # large-result stream. Byte offsets must stay valid for multibyte text.
    body = bytearray()
    for i in range(64):
        segment, = data["items"]
        chunk = segment["value"]
        check(segment["address"]["selector"]["path"] == ["1", str(i)]
              and chunk["segment"] == i and chunk["range"][0] == len(body)
              and chunk["record"] == item["value"]["record"], "segment order")
        body.extend(chunk["fragment"].encode())
        check(chunk["range"][1] == len(body), "segment range")
        if chunk["last"]:
            break
        check(data["next"] is not None, "missing segment")
        data = read(LOCAL, receipt, page(data["next"]))
    check(chunk["last"] and sha(body) == chunk["record"], "incomplete record")
    address = dict(item["address"], selector={"cell": "A1"})
    read(LOCAL, receipt, {"address": address}, lose=True)
    cell = read(LOCAL, receipt, {"address": address})["item"]["value"]
    check(cell == json.loads(body)["cells"]["A1"] and cell["cache"]["lexeme"] == value, "oversize read")
    return len(value.encode())


def exercise(directory):
    book = (prepare() / "estimates/EST-XLS-SSR-002.xls").read_bytes()
    directory.chmod(0o755)
    (directory / "book.xls").write_bytes(book)
    origin = [dict(kind="bundle", id="root", version="a", inventory="first", ordinal=1),
              dict(kind="bundle", id="inner", version="b", inventory="second", ordinal=0)]
    os.environ["FS_INPUT"] = str(directory)
    os.environ["FS_ALLOWED_PATHS"] = json.dumps([dict(occurrence="slot", origin=origin)])
    manifest = dict(v=1, delivery_key="book", version_no=1, sha=sha(book), bytes=len(book), acl="acl",
                    external=dict(kind="document", object_key="book", version_key="1", occurrence="slot"),
                    origin=origin)
    (directory / "manifest").write_bytes(encode(manifest))
    for f in directory.iterdir():
        f.chmod(0o444)
    fresh(PROJECT)
    try:
        output("up", "-d", "--wait")

        def send(user, key):
            return json.loads(output("run", "--rm", "--no-deps", "--user", user, "client",
                                     "send", "/input/book.xls", key))["data"]

        local, host = send(LOCAL, "book"), send(HOST, "@/input/manifest")
        check(local["rev"] != host["rev"], "merged revisions")
        first_local, first_host = first(LOCAL, local), first(HOST, host)
        check(first_local["snap"] != first_host["snap"], "merged snapshots")
        before = counts()
        one = read(HOST, host, page(limit=1))
        check(one["next"]["index"] == 1, "expected continuation in grouped block")
        continuation = page(one["next"], 1)
        read(HOST, host, continuation, lose=True)
        recovered = read(HOST, host, continuation)
        check(recovered["items"] == first_host["items"][1:2], "lost response")
        results = dict(host=walk(HOST, host, 7), local=walk(LOCAL, local, 128))
        item = next(i for i in first_host["items"] if i["value"]["row"] == 2)
        point = {"address": item["address"]}
        cell = {"address": dict(item["address"], selector={"cell": "E2"})}
        check(read(HOST, host, point)["item"] == item, "row address")
        check(read(HOST, host, cell)["item"]["value"] == item["value"]["cells"]["E2"], "cell address")
        read(LOCAL, host, page(), error="Denied")
        read(HOST, local, page(), error="Denied")
        read(LOCAL, local, point, error="Denied")
        read(LOCAL, local, continuation, error="Denied")
        read(LOCAL, local, {"address": dict(item["address"], rev=local["rev"])}, error="Denied")
        read(HOST, dict(host, request_sha=local["request_sha"]), page(), error="Denied")
        read(HOST, host, page(dict(one["next"], index=0)), error="Denied")
        for change in (dict(space="other"), dict(part="sheet2"), {"ref": "row1"},
                       dict(selector={"cell": "E3"}), dict(selector={"kind": "record", "path": ["1"]})):
            read(HOST, host, {"address": dict(item["address"], **change)}, error="Denied")
        read(HOST, host, page(limit=129), error="BadSchema")
        read(HOST, host, page(limit=0), error="BadSchema")
        read(HOST, host, page(), error="BadSchema", change=lambda b: b'{"source":"local",' + b[1:])
        read(HOST, host, page(), error="BadSchema", change=lambda b: b.replace(b'"v":1', b'"v":2'))
        read(HOST, host, page(), error="BadSchema", change=lambda b: b'{"v":1,' + b[1:])
        output("restart", "app")
        output("up", "-d", "--wait", "--no-deps", "app")
        check(read(HOST, host, continuation) == recovered and read(HOST, host, point)["item"] == item,
              "restart changed snapshot")
        check(before == counts() and before[-1] == 0, "new work")
        output("exec", "-T", "policy", "/fasynthes", "revoke", "host/bundle/root/a")
        # Before the independent logs agree, even a new handshake must fail.
        read(HOST, host, continuation, error="offline")
        check(app("reconcile")["epoch"] == 2, "reconciliation")
        for query in (continuation, point, cell, page()):
            read(HOST, host, query, error="Denied")
        check(read(LOCAL, local, page()) == first_local, "independent grant")
        results["stream_bytes"] = oversized(directory / "big.xlsx")
        print("PASS", PROJECT, json.dumps(results))
    finally:
        compose(PROJECT, "down", "-v")


if __name__ == "__main__":
    for key in ("FS_LOCAL", "FS_HOST", "FS_CLIENT_USER", "FS_RUNTIME"):
        os.environ.pop(key, None)
    private(RUNS)
    with Scratch() as tmp:
        exercise(Path(tmp))
