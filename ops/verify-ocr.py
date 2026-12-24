"""D18 and real CPU OCR on generated pixels. Only the operator controls the trial."""
from base64 import b64decode
from contextlib import contextmanager
import json
import os
from pathlib import Path
import runpy
import shutil
import sys
import tempfile
import time

from authority import barrier
from corpus import ROOT, RUNS, check, private
from corpus_run import PROJECT, app, output
from volumes import compose, fresh, images, restore, save

sys.path.insert(0, str(ROOT))
from adapters.wire import encode, sha
from ops.ocr.synthetic import REGIONS, fixture
from ops.ocr.trial import Trial
from worker import STATS

bridge = runpy.run_path(str(ROOT / "ops/verify-host-read.py"))
CLONE = PROJECT + "copy"
USERS = {"local": bridge["LOCAL"], "host": bridge["HOST"]}
ORIGIN = [dict(kind="bundle", id=name, version="a", inventory="test", ordinal=n)
          for n, name in enumerate(("root", "inner"))]


def inputs(folder, data):
    folder.mkdir()
    folder.chmod(0o755)
    manifest = dict(v=1, delivery_key="scan", version_no=1, sha=sha(data), bytes=len(data), acl="acl",
                    external=dict(kind="document", object_key="scan", version_key="1", occurrence="scan"),
                    origin=ORIGIN)
    (folder/"scan.xlsx").write_bytes(data)
    (folder/"manifest").write_bytes(encode(manifest))
    for file in folder.iterdir():
        file.chmod(0o444)
    os.environ.update(FS_INPUT=str(folder), FS_ALLOWED_PATHS=json.dumps([dict(occurrence="scan", origin=ORIGIN)]))


def send(binding, data, png):
    user = USERS[binding]
    key = "scan" if binding == "local" else "@/input/manifest"
    receipt = json.loads(output("run", "--rm", "--no-deps", "--user", user, "client",
                                "send", "/input/scan.xlsx", key))["data"]
    page = bridge["first"](user, receipt)
    item, = page["items"]
    cell = dict(item["address"], selector=dict(cell="A1"))
    value = item["value"]["cells"]["A1"]
    check(page["next"] is None and page["part"]["state"] == "stored" and
          b64decode(value["cache"]["lexeme"], validate=True) == png, "raster")
    return dict(receipt=receipt, cell=cell, value_sha=sha(value), reader=page["reader"],
                original=sha(data), png=sha(png), origin=ORIGIN if binding == "host" else [])


def access(project):
    @contextmanager
    def guard(binding, source):
        with barrier(project) as lock:
            result = bridge["read"](USERS[binding], source["receipt"], {"address": source["cell"]},
                                    project=project)
            item = result["item"]
            check(item["address"] == source["cell"] and sha(item["value"]) == source["value_sha"],
                  "source_changed")
            check(lock.poll() is None, "barrier_lost")
            yield b64decode(item["value"]["cache"]["lexeme"], validate=True)
            check(lock.poll() is None, "barrier_lost")
    return guard


def stored(trial, job):
    status = trial.request(job, run=True)
    check(status == dict(state="stored", job=sha(job)), str(status))
    result = trial.request(job)
    check(result["state"] == "review", str(result))
    return result


def gap(result, reason):
    check(result == dict(state="gap", reason=reason), "expected gap: "+reason)
    return result["reason"]


def stable(rows):
    return [{k: v for k, v in row.items() if k != "resources"} for row in rows]


def exercise(root, data, png):
    sources = {key: send(key, data, png) for key in USERS}
    opens = app("ready")["opens"]
    ledger, cache = root/"authority.db", root/"cache"
    trial = Trial(ledger, cache, access(PROJECT), create=True)
    expiry = int(time.time()) + 1200

    def activate(binding, name, regions=REGIONS):
        return trial.activate(binding, sources[binding], png, regions, [name], expiry)

    old = activate("host", "e05", REGIONS[:2])
    earlier = stored(trial, old)
    direct, host = activate("local", "e05"), activate("host", "best")
    paired = [dict(job=job, result=stored(trial, job)) for job in (direct, host)]
    faults = dict(stale=gap(trial.request(old), "stale_grant"))
    count = len(STATS)
    save(PROJECT, root/"backup")
    shutil.copytree(cache, root/"snapshot")
    restore(CLONE, root/"backup")
    trial = Trial(ledger, root/"snapshot", access(CLONE))
    for pair in paired:
        check(stored(trial, pair["job"]) == pair["result"], "restored replay")
    check(len(STATS) == count, "repeated OCR")
    faults["restored_rows"] = sum(len(p["result"]["rows"]) for p in paired)

    def interrupt(job, action, reason):
        before = len(STATS)
        active = dict(job, repeat=1)
        result = trial.request(active, run=True, after_crop=lambda n: action() if n == 1 else None)
        check(len(STATS) == before + 1, "late worker")
        with trial.transaction() as db:
            check(trial.read(db, sha(active)) is None, "published partial result")
        return gap(result, reason)

    faults["active_profile"] = interrupt(host, lambda: trial.revoke(host), "profile_revoked")
    # Open a second copy of the pre-revoke results. The authority is never rolled back.
    trial = Trial(ledger, cache, access(CLONE))
    faults["restored_profile"] = gap(trial.request(host), "profile_revoked")
    check(trial.request(direct) == paired[0]["result"], "independent after profile revoke")
    rollback = activate("host", "e05", REGIONS[:2])
    back = stored(trial, rollback)
    check(stable(earlier["rows"]) == stable(back["rows"]) and old["grant"] == rollback["grant"]
          and old["epoch"] < host["epoch"] < rollback["epoch"], "rollback")
    faults["reused_epoch"] = gap(trial.request(old), "stale_grant")

    def command(service, *args):
        return json.loads(compose(CLONE, "exec", "-T", service, "/fasynthes", *args,
                                  capture_output=True, timeout=20).stdout)

    def revoke():
        check(command("policy", "revoke", "host/bundle/root/a")["epoch"] == 2, "revoke")

    faults["active_parent"] = interrupt(rollback, revoke, "authority_unavailable")
    faults["lag"] = [gap(trial.request(job), "authority_unavailable") for job in (rollback, direct)]
    faults["source_epoch"] = command("app", "reconcile")["epoch"]
    faults["parent"] = gap(trial.request(rollback), "source_denied")
    check(trial.request(direct) == paired[0]["result"], "independent after parent revoke")
    status = command("app", "ready")
    check(status["opens"] == opens and status["calls"] == 0, "external effect")
    with trial.transaction() as db:
        gaps = db.execute("SELECT * FROM gaps ORDER BY rowid").fetchall()
    return dict(protocol="ocr/14", project=PROJECT, restored=CLONE, images=images(), paired=paired,
                faults=faults, gaps=gaps, rollback=[dict(job=old, result=earlier), dict(job=rollback, result=back)],
                independent=sha(paired[0]["result"]), calls=status["calls"])


if __name__ == "__main__":
    for key in ("FS_LOCAL", "FS_HOST", "FS_CLIENT_USER", "FS_RUNTIME"):
        os.environ.pop(key, None)
    os.umask(0o077)
    private(RUNS)
    with tempfile.TemporaryDirectory(dir=RUNS) as tmp:
        root = Path(tmp)
        data, png = fixture()
        inputs(root/"inputs", data)
        fresh(PROJECT)
        fresh(CLONE)
        try:
            output("up", "-d", "--wait")
            report = exercise(root, data, png)
            path = RUNS/(PROJECT+"-ocr.json")
            path.write_text(json.dumps(report, indent=2)+"\n")
            runpy.run_path(str(ROOT / "ops/check-ocr.py"))["summarize"](path)
            print("PASS", path)
        finally:
            for project in (CLONE, PROJECT):
                compose(project, "down", "-v")
