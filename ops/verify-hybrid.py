"""Stage 13. Only the test supervisor can start Compose and inspect the logs."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import time

from corpus import ROOT, RUNS, check, private
from corpus_run import PROJECT, app, output
from volumes import IMAGES, compose, fresh, images, restore, save

sys.path.insert(0, str(ROOT))
from adapters.providers.hybrid import decisions
from adapters.wire import encode, sha
from ops.hybrid.books import CASES, book
from ops.hybrid.trial import Approval, Denied, trial

bridge = runpy.run_path(str(ROOT / "ops/verify-host-read.py"))
CLONE = PROJECT + "copy"
LOCAL, HOST = bridge["LOCAL"], bridge["HOST"]
ORIGIN = [dict(kind="bundle", id=name, version="a", inventory="test", ordinal=n)
          for n, name in enumerate(("root", "inner"))]


def inputs(folder):
    folder.mkdir()
    folder.chmod(0o755)
    paths = []
    for name in CASES:
        (folder/(name+".xlsx")).write_bytes(book(name))
    for key in ("review", "pending"):
        paths.append(dict(occurrence=key, origin=ORIGIN))
        raw = book("review")
        command = dict(v=1, delivery_key=key, version_no=1, sha=sha(raw), bytes=len(raw), acl="acl",
                       external=dict(kind="document", object_key=key, version_key="1", occurrence=key),
                       origin=ORIGIN)
        (folder/key).write_bytes(encode(command))
    for file in folder.iterdir():
        file.chmod(0o444)
    os.environ.update(FS_INPUT=str(folder), FS_ALLOWED_PATHS=json.dumps(paths))


def analyze(name, source, key):
    user, delivery = (HOST, "@/input/"+key) if source == "host" else (LOCAL, key)
    receipt = json.loads(output("run", "--rm", "--no-deps", "--user", user, "client",
                                "send", "/input/"+name+".xlsx", delivery))["data"]
    page = bridge["first"](user, receipt)
    items = []
    while True:
        check(page["expected"] == 1 and page["part"]["state"] == "stored"
              and page["part"]["id"] == "sheet1", str(page["part"]))
        items.extend(page["items"])
        if page["next"] is None:
            break
        check(page["items"] and len(items) < 32, "unexpected continuation")
        page = bridge["read"](user, receipt, bridge["page"](page["next"]))
    windows, targets = [], []
    for n, item in enumerate(items, 1):
        row = item["value"]
        check(row["row"] == n and row["cells"][f"D{n}"]["cache"]["lexeme"] == "8675309", "canary")

        def cell(col):
            coordinate = f"{col}{n}"
            return dict(item=coordinate, address=dict(item["address"], selector=dict(cell=coordinate)))

        target = cell("C")
        targets.append(dict(v=1, space=page["space"], rev=receipt["rev"], snap=page["snap"],
                            part="sheet1", ref=f"row{n}", selector={"cell": f"C{n}"}))
        context = [cell("A"), cell("B")] if row["cells"][target["item"]]["formula"] else []
        windows.append(dict(targets=[target], context=context, prior=[]))
    check(len(targets) == len(CASES[name]), "inventory")
    plan = encode(dict(default="decimal", windows=windows)).decode()
    start = time.monotonic_ns()
    run = app("library", source, "analyze", key, plan)["run"]
    result = app("library", source, "outcome", run)
    choices = decisions(result)
    local_us = (time.monotonic_ns()-start)//1000
    check(app("library", source, "analyze", key, plan)["run"] == run, "local replay")
    for d, address in zip(choices, targets, strict=True):
        obs = d.evidence["observations"][d.evidence["target"]]
        check(obs["original_sha"] == sha(book(name)) and obs["address"] == address
              and obs["reader"] == page["reader"], "observation")
    return choices, targets, Access(source, run, sha(result)), local_us


class Access:
    def __init__(self, source, run, fingerprint, project=PROJECT):
        self.project = project
        self.source, self.run, self.fingerprint = source, run, fingerprint

    @contextmanager
    def __call__(self, action, decision):
        # The same inode as Policy::revoke. Only this disposable supervisor
        # can hold a shared lock over the gap between CLI read and physical send.
        cmd = ["docker", "run", "--rm", "-i", "--network", "none", "--pull=never",
               "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
               "--user", "34:33", "-v", self.project+"_authority:/store:ro", "--entrypoint",
               "flock", IMAGES[1], "-s", "-w", "4", "/store/denials",
               "sh", "-ec", "echo locked; read -r done"]
        with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as lock:
            try:
                check(lock.stdout.readline() == b"locked\n", "no lock")
                start = time.monotonic()
                try:
                    def request(*args):
                        return json.loads(compose(self.project, "exec", "-T", "app", "/fasynthes",
                                                  *args, capture_output=True, timeout=15).stdout)
                    current = request("library", self.source, "outcome", self.run)
                    epoch = request("ready")["epoch"]
                except subprocess.CalledProcessError as error:
                    raise Denied("access") from error
                check(sha(current) == self.fingerprint and decision in decisions(current), "stale")
                if lock.poll() is not None or time.monotonic()-start >= 3:
                    raise Denied("section")
                yield epoch
            finally:
                lock.communicate(b"done\n", timeout=10)
                check(lock.returncode == 0, "barrier lost")


def approval(d, route="responses", budget=4):
    return Approval(sha(d.record()), 1, int(time.time())+600, budget, route, True, True)


def blocked(fn):
    try:
        fn()
    except Denied:
        return
    raise AssertionError("disclosure")


def exercise(root):
    docs = {name: analyze(name, "host" if name == "review" else "local", name) for name in CASES}
    direct, _, direct_access, _ = analyze("review", "local", "direct")
    pending, _, pending_access, _ = analyze("review", "host", "pending")
    print("local", {name: [d.cause for d in doc[0]] for name, doc in docs.items()})
    opens = app("ready")["opens"]
    saved, rows = [], []
    start = time.monotonic_ns()
    store = root/"paired"
    with trial(store, create=True) as session:
        for name, (choices, addresses, access, _) in docs.items():
            for n, (d, address) in enumerate(zip(choices, addresses, strict=True), 1):
                grant = None if name == "limits" and n == 6 else approval(d, budget=3)
                session.process(d, grant, access)
                if session.journal.execute("SELECT 1 FROM calls WHERE id=?", (d.key,)).fetchone():
                    session.settle(d.key)
                released = session.issue(d, grant, access)
                saved.append((d, grant, access, released))
                rows.append(dict(document=name, address=address, decision=d.record(), result=released,
                                 audit=session.audit(d.key)))
        extra_us = (time.monotonic_ns()-start)//1000
        calls = list(session.journal.execute("SELECT * FROM calls ORDER BY rowid"))
        check(len(calls) == session.used() == 2, "accounting")
        before = session.digest()
    print("paired", [(r["result"]["state"], r["result"]["reason"]) for r in rows])
    save(PROJECT, root/"backup")
    restore(CLONE, root/"backup")
    with trial(store) as session:
        for d, grant, access, result in saved:
            restored = Access(access.source, access.run, access.fingerprint, CLONE)
            session.process(d, grant, restored)
            check(session.issue(d, grant, restored) == result, "cache")
        check(before == session.digest(), "repeat effect")
        host, grant, access, _ = saved[2]
        check(host.packet and access.source == "host", "revocation target")
        loss = direct[0]
        late = approval(loss, "compatible")
        with trial(root/"faults", create=True) as faults:
            faults.process(loss, late, direct_access, fault="lost")
            check(faults.issue(loss, late, direct_access)["reason"] == "unknown"
                  and faults.used() == 2, "lost response")
        with trial(root/"faults") as faults:
            faults.process(loss, late, direct_access)
            faults.settle(loss.key)
            faults.settle(loss.key)
            lost = faults.audit(loss.key)
            check(faults.used() == 1 and lost["paid"] == 1 and lost["transport"] == "unknown"
                  and lost["quality"] == "blocked", "late bill")

            @contextmanager
            def revoke(action, decision):
                if action == "call.armed":
                    output("exec", "-T", "policy", "/fasynthes", "revoke", "host/bundle/root/a")
                with pending_access(action, decision) as epoch:
                    yield epoch

            faults.process(pending[0], approval(pending[0]), revoke)
            refused = faults.audit(pending[0].key)
            check(faults.journal.execute("SELECT count(*) FROM calls").fetchone() == (1,)
                  and faults.used() == 3 and refused["transport"] == "revoked"
                  and [op for op, _ in refused["steps"]] == ["arm"], "second effect or lost reserve")
            blocked(lambda: session.issue(host, grant, access))
            blocked(lambda: faults.issue(loss, late, direct_access))
            check(app("reconcile")["epoch"] == 2, "epoch")
            blocked(lambda: session.issue(host, grant, access))
            blocked(lambda: faults.issue(pending[0], None, pending_access))
            check(faults.issue(loss, late, direct_access)["reason"] == "unknown", "independent")
            check(session.digest() == before, "revocation changed history")
    check(opens == app("ready")["opens"] and app("ready")["calls"] == 0, "original reopened")
    return dict(protocol="hybrid/13", project=PROJECT, images=images(), rows=rows, calls=calls,
                local_us=sum(doc[3] for doc in docs.values()), extra_us=extra_us,
                restored=CLONE, lost_attempt=lost, revoked_attempt=refused,
                faults=dict(lost=1, frozen=2, late_paid=1, physical=1, revoked_before_send=1,
                            lag_blocked=2, denied_after=2, independent=1, epoch=2, replays=len(saved)))


def main():
    for key in ("FS_LOCAL", "FS_HOST", "FS_CLIENT_USER", "FS_RUNTIME"):
        os.environ.pop(key, None)
    os.umask(0o077)
    private(RUNS)
    with tempfile.TemporaryDirectory(dir=RUNS) as tmp:
        root = Path(tmp)
        inputs(root/"inputs")
        fresh(PROJECT)
        fresh(CLONE)
        try:
            output("up", "-d", "--wait")
            report = exercise(root)
            path = RUNS/(PROJECT+"-hybrid.json")
            path.write_text(json.dumps(report, indent=2)+"\n")
            # Load labels only after both passes, fault injection and restart.
            runpy.run_path(str(ROOT / "ops/check-hybrid.py"))["summarize"](path)
            print("PASS", path)
        finally:
            for project in (CLONE, PROJECT):
                compose(project, "down", "-v")


if __name__ == "__main__":
    main()
