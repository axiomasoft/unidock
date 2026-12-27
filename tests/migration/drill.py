"""One disposable writer. No production sockets, cleanup tickets or paid clients."""

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from cryptography.fernet import Fernet

from adapters.wire import encode, require, sha
from ops.scratch import Scratch

from .cluster import Cluster
from .recovery import Effects, Versions, Witness, durable, unavailable


def elapsed(start):
    return round(time.monotonic() - start, 4)


def fixture(test, case, root):
    env = dict(os.environ, FS_PITR_DIR=str(root))
    if test == "migration":
        env["FS_SOCKET"] += "/new"
    subprocess.run(
        [
            "cargo",
            "test",
            "--offline",
            "--locked",
            "-p",
            "unidock-cli",
            "--features",
            "lab",
            "--test",
            test,
            "--",
            case,
            "--exact",
            "--include-ignored",
            "--nocapture",
        ],
        env=env,
        check=True,
        timeout=120,
    )
    require(
        (root / "delta.json" if test == "migration" else root / "pair").is_file(),
        "test skipped",
    )


def audit(pg, node, dbs):
    # Compare every row, including gaps, addresses, ACL, charges, holds, and inbox state.
    # No absolute paths or identifiable row hashes in the public report.
    result = {}
    for db in dbs:
        query = r"""
        SET TIME ZONE 'UTC';
        SELECT format('SELECT %L,count(*),encode(sha256(convert_to(coalesce(string_agg(to_jsonb(t)::text,chr(10) ORDER BY to_jsonb(t)::text),''''),''UTF8'')),''hex'') FROM %I.%I t',
          schemaname||'.'||tablename,schemaname,tablename)
        FROM pg_tables WHERE schemaname IN ('fs','sink','shadow') OR (schemaname='public' AND tablename='pending') ORDER BY 1
        \gexec
        """
        rows = pg.sql(query, db, node).splitlines()
        require(rows, "no schema")
        result[db] = {k: (int(n), h) for k, n, h in (s.split("|") for s in rows)}
    return result


def same(left, right):
    require(left == right, "projection mismatch")


def capacity(pg):
    start = time.monotonic()
    lsn = pg.sql("SELECT pg_current_wal_insert_lsn()")
    require(re.fullmatch("[A-F0-9]+/[A-F0-9]+", lsn), "lsn")
    pg.sql("""CREATE TABLE arrivals(id bigint PRIMARY KEY, owner int NOT NULL,
         fingerprint bytea NOT NULL, hold boolean NOT NULL, revoked boolean DEFAULT false);
         INSERT INTO arrivals SELECT n,n%1000,sha256(int8send(n)),true FROM generate_series(1,2000000) n;
         CREATE INDEX by_owner ON arrivals(owner); ANALYZE arrivals;""")
    seconds = elapsed(start)
    size, wal = map(
        int,
        pg.sql(
            f"SELECT pg_total_relation_size('arrivals'),pg_wal_lsn_diff(pg_current_wal_insert_lsn(),'{lsn}')"
        ).split("|"),
    )
    start = time.monotonic()
    pg.sql("UPDATE arrivals SET revoked=true WHERE owner=7")
    revoke = elapsed(start)
    require(
        pg.sql(
            "SELECT count(*),count(*) filter(where revoked),bool_and(hold) FROM arrivals"
        )
        == "2000000|2000|t",
        "hold lost",
    )
    return {
        "kind": "metadata_only",
        "rows": 2000000,
        "bytes": size,
        "wal": wal,
        "seconds": seconds,
        "rows_per_second": round(2000000 / seconds),
        "revoke_2000_seconds": revoke,
    }


def failures(root, space, original):
    versions = Versions(root / "versions")
    v1 = versions.put("edition1", original)
    early = root / "early"
    shutil.copytree(versions.path, early)
    v2 = versions.put("edition2", original + b" v2")
    manifest = [v1, v2]
    altered = root / "altered"
    shutil.copytree(versions.path, altered)
    shutil.copyfile(altered / "edition1", altered / "edition2")
    denied = [
        unavailable(
            "lost key", lambda: versions.verify(manifest, Fernet.generate_key())
        ),
        unavailable(
            "missing held version",
            lambda: versions.verify(manifest, versions.key, early),
        ),
        unavailable(
            "wrong version", lambda: versions.verify(manifest, versions.key, altered)
        ),
        unavailable("orphan", lambda: versions.verify([v1], versions.key)),
    ]
    versions.verify(manifest, versions.key)
    journal = Witness(root / "actions", root / "heads", space)
    journal.append("grant.revoked", "g", {"scope": "training"})
    old = root / "old"
    shutil.copyfile(journal.path, old)
    effect = Effects(journal)
    item = {"scope": "synthetic-invoice", "reserve": 10}
    effect.arm("channel/send/call/1", item)
    # double accepted the request and crashed before returning a response
    durable(root / "mock", encode(item))
    journal.append("retire.preview", "versions/edition1/1/ticket", {"scope": "retain"})
    torn = root / "torn"
    durable(torn, journal.path.read_bytes()[:-1])
    denied.extend(
        [
            unavailable("stale journal", lambda: journal.verify(old)),
            unavailable("journal digest", lambda: journal.verify(torn)),
            unavailable(
                "journal unavailable", lambda: journal.verify(root / "missing")
            ),
        ]
    )
    for key in ("channel/send/call/1", "channel/other/call/1"):
        denied.append(
            unavailable(
                "reconcile only", lambda key=key: Effects(journal).arm(key, item)
            )
        )
    frozen = effect.frozen({"channel/send/call/1": item})
    require(
        sum(frozen.values()) == 10 and (root / "mock").read_bytes() == encode(item),
        "charge",
    )
    return journal, denied, sum(f.stat().st_size for f in versions.path.iterdir())


def run(pg, root):
    for db in ("fs", "recipient"):
        pg.sql(Path(__file__).with_name("audit.sql").read_text(), db)
    pg.backup()
    fixture("review", "layered_correction", root)
    info = root
    pair = (info / "pair").read_text().split()
    require(
        len(pair) == 2
        and all(re.fullmatch("(fs|recipient)[a-f0-9]+", d) for d in pair),
        "db pair",
    )
    fs, sink = pair
    dbs = [fs, sink, "fs", "recipient"]
    original = (info / "original").read_bytes()
    blobs = set(pg.sql("SELECT encode(sha,'hex') FROM fs.lib_blob", fs).splitlines())
    require(
        sha(original) in blobs
        and pg.sql("SELECT DISTINCT encode(sha,'hex') FROM fs.lib_revision", fs) == sha(original),
        "object",
    )
    # Compare the same original as bytea and managed immutable encrypted versions.
    pg.sql(f"CREATE TABLE held AS SELECT decode('{original.hex()}','hex') AS body")
    space = pg.sql("SELECT space FROM fs.lib_gate", fs)
    journal, denied, encrypted = failures(root, space, original)
    # A provider double has one effect but no ACK. A retention double has
    # only a tombstone (there is no physical delete primitive here).
    journal.append("retire.unknown", "mock/store/v7/ticket", {"scope": "version7"})
    durable(root / "tombstone", b"mock/store/v7/ticket")
    for db in pair:
        pg.sql(
            "CREATE TABLE public.pending(k text PRIMARY KEY); INSERT INTO public.pending VALUES('frozen'),('mock_tombstone')",
            db,
        )
    if os.environ.get("FS_EXP4") == "1":
        print("EXP-4: five-minute window after mock effects", flush=True)
        time.sleep(300)
    age = float(
        pg.sql(
            "SELECT extract(epoch FROM clock_timestamp()-revoked) FROM fs.rev_training_revocation WHERE grant_id='g'",
            fs,
        )
    )
    base, wal = pg.seal()
    source = audit(pg, "ipc", dbs)
    start = time.monotonic()
    old = pg.restore("before_denial")
    require(
        pg.sql("SELECT ready FROM fs.lib_gate", fs, old) == "t", "test requires stale ready"
    )
    require(
        pg.sql(
            "SET search_path=fs,pg_catalog; SELECT count(*) FROM fs.eligible_amendment WHERE grant_id='g'",
            fs,
            old,
        )
        == "1",
        "old grant",
    )
    stale = audit(pg, old, dbs)
    for outdated in ((fs,), (sink,), (fs, sink)):
        mixed = {db: stale[db] if db in outdated else source[db] for db in dbs}
        denied.append(
            unavailable("projection mismatch", lambda mixed=mixed: same(source, mixed))
        )
    for db in pair:
        require(
            pg.sql("SELECT to_regclass('public.pending') IS NULL", db, old) == "t",
            "not old WAL",
        )
    pending = [f for f in journal.verify() if f["kind"] == "retire.unknown"]
    require(
        len(pending) == 1 and pending[0]["key"] == (root / "tombstone").read_text(),
        "unreconciled version",
    )
    grant = journal.verify()[0]
    require(grant["kind"] == "grant.revoked" and grant["key"] == "g", "revocation")
    pg.sql(
        "INSERT INTO fs.rev_training_revocation VALUES('g','owner',sha256('stop'))", fs, old
    )
    require(
        pg.sql(
            "SET search_path=fs,pg_catalog; SELECT count(*) FROM fs.eligible_amendment WHERE grant_id='g'",
            fs,
            old,
        )
        == "0",
        "grant reopened",
    )
    old_seconds = elapsed(start)
    start = time.monotonic()
    new = pg.restore("after_denial")
    for db in pair:
        require(
            pg.sql("SELECT string_agg(k,',' ORDER BY k) FROM public.pending", db, new)
            == "frozen,mock_tombstone",
            "lost effect",
        )
    same(source, audit(pg, new, dbs))
    require(
        pg.sql("SELECT encode(sha256(body),'hex') FROM held", node=new)
        == sha(original),
        "PG original",
    )
    require(
        pg.sql("SELECT bool_and(raw_sha=sha256(body)) FROM fs.lib_block", fs, new) == "t",
        "block",
    )
    # The protected historical version must not even enter retiring.
    pg.sql(
        """SET search_path=fs,pg_catalog;
        DO $$ BEGIN
          PERFORM demand(EXISTS(SELECT FROM pol_original_hold WHERE released IS NULL),'hold missing');
          BEGIN
            PERFORM arm_retirement(g.epoch,g.policy_sha,'preview',r.store,r.object_id,r.ver,sha256('preview'))
              FROM lib_gate g CROSS JOIN lib_replica r;
            RAISE EXCEPTION 'unexpected retirement';
          EXCEPTION WHEN raise_exception THEN
            IF SQLERRM NOT IN ('protected replica','held') THEN RAISE; END IF;
          END;
          PERFORM demand(NOT EXISTS(TABLE pol_retirement),'retirement ticket');
        END $$;""",
        fs,
        new,
    )
    recovery = elapsed(start)
    # Outside the copied data directory, record the writer change after fencing the previous writer.
    pg.sql("ALTER SYSTEM SET default_transaction_read_only=on")
    pg.sql("SELECT pg_reload_conf()")
    require(pg.sql("SHOW transaction_read_only") == "on", "old writer")
    journal.append("writer", "new", {"scope": sha(source)}, 2)
    journal.append("grant.revoked", "h", {"scope": "subject"}, 2)
    pg.sql(
        "INSERT INTO fs.rev_training_revocation VALUES('h','owner',sha256('subject'))",
        fs,
        new,
    )
    fixture("migration", "post_cut", root)
    meta = json.loads((root / "delta.json").read_bytes())
    # Freeze all writes for the reverse copy. Host audit keeps original receipt keys.
    pg.sql("ALTER SYSTEM SET default_transaction_read_only=on", node=new)
    pg.sql("SELECT pg_reload_conf()", node=new)
    require(pg.sql("SHOW transaction_read_only", node=new) == "on", "new writer")
    final = audit(pg, new, dbs)
    denied.append(unavailable("projection mismatch", lambda: same(source, final)))
    require(
        [f["key"] for f in journal.verify() if f["kind"] == "writer"] == ["new"],
        "premature rollback",
    )
    start = time.monotonic()
    back = pg.reverse()
    same(final, audit(pg, back, dbs))
    require(
        pg.sql("SELECT count(*) FROM fs.rev_training_revocation", fs, back) == "2",
        "reverse grants",
    )
    # Both shadowed databases were created empty before the cut.
    # This separate replay checks that a consistent backup did not mask a lost change.
    replay = Path(__file__).with_name("replay.sql").read_text()
    positions = {}
    for db in ("fs", "recipient"):
        cut = pg.sql(
            "SELECT pos FROM shadow.cut WHERE pos>0 AND pos=(SELECT count(*) FROM shadow.delta) AND pos=(SELECT max(pos) FROM shadow.delta) AND (SELECT min(pos) FROM shadow.delta)=1",
            db,
            back,
        )
        positions[db] = int(cut)
        require(
            all(
                count == 0
                for key, (count, _) in source[db].items()
                if not key.startswith("shadow.")
            ),
            "nonempty seed",
        )
        pg.sql(
            "SET default_transaction_read_only=off; SET TIME ZONE 'UTC';" + replay,
            db,
            back,
        )
    for directory in ["originals", "host", "policy", "steps", "executor"]:
        copied = root / ("back-" + directory)
        shutil.copytree(root / directory, copied)
        require(
            {f.name: sha(f.read_bytes()) for f in copied.iterdir()}
            == {f.name: sha(f.read_bytes()) for f in (root / directory).iterdir()},
            "external delta",
        )
    receipts = {
        json.loads(f.read_bytes())["request_sha"]
        for f in (root / "back-host").iterdir()
    }
    require(
        set(
            pg.sql(
                "SELECT encode(request_sha,'hex') FROM fs.lib_acquisition", "fs", back
            ).splitlines()
        )
        == receipts
        and len(receipts) == 3,
        "D18",
    )
    objects = {f.name: sha(f.read_bytes()) for f in (root / "back-originals").iterdir()}
    for line in pg.sql(
        "SELECT object_id,encode(sha,'hex') FROM fs.lib_replica WHERE state='held'",
        "fs",
        back,
    ).splitlines():
        key, digest = line.split("|")
        require(objects[key] == digest, "original")
    require(
        pg.sql(
            "SELECT remaining=ceiling+(SELECT sum(delta) FROM fs.wrk_ledger) AND remaining=99 FROM fs.wrk_wallet",
            "fs",
            back,
        )
        == "t",
        "balance",
    )
    require(
        pg.sql(
            "SET search_path=fs,pg_catalog; SELECT count(*) FILTER(WHERE path_ok(rev)),count(*) FROM lib_revision",
            "fs",
            back,
        )
        == "2|3",
        "revocation",
    )
    address = meta["address"]
    require(address["selector"] == {"cell": "F3"}, "selector")
    raw = encode(address).hex()
    require(
        pg.sql(
            f"""SET search_path=fs,pg_catalog;
         WITH x AS (SELECT convert_from(decode('{raw}','hex'),'utf8')::jsonb a)
         SELECT count(*) FROM x, lib_gate g, lib_snapshot s JOIN lib_anchor t USING(snap) JOIN lib_block b USING(snap,part,n)
         WHERE g.space::text=a->>'space' AND s.rev=a->>'rev' AND s.snap=a->>'snap'
         AND t.part=a->>'part' AND t.ref=a->>'ref' AND readable(s.snap,t.ref)
         AND b.packed_sha=sha256(b.body) AND (b.codec<>'json1' OR b.raw_sha=sha256(b.body)) AND t.locator=b.bounds""",
            "fs",
            back,
        )
        == "1",
        "old address",
    )
    journal.append("writer", "reverse", {"scope": sha(final)}, 3)
    pg.stop_writer()
    pg.sql("ALTER SYSTEM RESET default_transaction_read_only", node=back)
    pg.sql("SELECT pg_reload_conf()", node=back)
    require(pg.sql("SHOW transaction_read_only", node=back) == "off", "return")
    rollback = elapsed(start)
    return {
        "postgres": pg.sql("SHOW server_version"),
        "backup": base,
        "wal": wal,
        "old_pitr_s": old_seconds,
        "verified_pitr_s": recovery,
        "reverse_s": rollback,
        "denials": denied,
        "age_at_cut_s": age,
        "retire_unknown_mock": 1,
        "physical_deletes": 0,
        "restored_revocations": 2,
        "grant_reopened": False,
        "encrypted_bytes": encrypted,
        "original_bytes": len(original),
        "unknown_frozen_mock": 10,
        "reverse_cuts": positions,
        "mixed_stale_rejected": ["fs", "recipient", "both"],
        "ordered_replay": sorted(positions),
        "delta": {
            k: v[0]
            for db in ("fs", "recipient")
            for k, v in final[db].items()
            if v != source[db][k] and not k.startswith("shadow.")
        },
        "reverse_mismatches": 0,
        "writer_generations": 3,
        "revocation_us": meta["revoked_us"],
        "production": False,
    }


if __name__ == "__main__":
    os.umask(0o077)
    pg = Cluster()
    with Scratch() as d:
        try:
            result = run(pg, Path(d).resolve())
        finally:
            pg.stop_writer()
        pg.sql("ALTER SYSTEM RESET default_transaction_read_only")
        pg.sql("SELECT pg_reload_conf()")
        result["capacity"] = capacity(pg)
        print(json.dumps(result, indent=2))
        report_path = Path("target/reports/recovery.json")
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(result, indent=2) + "\n")
