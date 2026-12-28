"""Only the disposable supervisor may run SQL. Recipient roles see their own inbox."""

import json

from jsonschema import validate

from adapters.wire import require, sha
from ops.volumes import compose, utility
from tests.shadow.evidence import CONSUMERS, ROOT, command

MIGRATION = ROOT / "tests/migration"
APPLICATION = (ROOT / "crates/pg/sql/application.sql").read_text()
EVENT = json.loads((ROOT / "schemas/v1/event.json").read_bytes())
ACK = json.loads((ROOT / "schemas/v1/ack.json").read_bytes())


def sql(project, statement, database="fs", **variables):
    args = [part for k, v in variables.items() for part in ("-v", f"{k}={v}")]
    out = compose(
        project,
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
        database,
        *args,
        "-f",
        "-",
        input="SET search_path=pg_catalog,fs,public; SET TIME ZONE 'UTC';\n" + statement,
        text=True,
        capture_output=True,
        timeout=30,
    )
    return out.stdout.strip()


def setup(project, recipient):
    # Seed the existing installation as the first entries for the stage 08 replay.
    sql(
        project,
        (MIGRATION / "audit.sql").read_text()  # noqa: S608  # shadow test SQL from trusted fixture
        + """
    DO $$
    DECLARE t record;
    BEGIN
      FOR t IN SELECT tablename FROM pg_tables WHERE schemaname='fs' LOOP
        EXECUTE format('WITH entries AS (SELECT row_number() OVER () n,to_jsonb(r) body FROM fs.%I r)
          INSERT INTO shadow.delta SELECT pos+n,%L,''INSERT'',NULL,body FROM entries,shadow.cut',
          t.tablename,'fs.'||t.tablename);
        UPDATE shadow.cut SET pos=coalesce((SELECT max(pos) FROM shadow.delta),0);
      END LOOP;
    END $$;
    INSERT INTO wrk_subscriber(consumer,active,wire_version,event_kinds)
      SELECT c,true,1,ARRAY['head.promoted','revision.revoked','quality.changed']
      FROM unnest(ARRAY['alpha','beta']) c;
    """,
    )
    for c in CONSUMERS:
        sql(recipient, f"CREATE ROLE {c} NOLOGIN; CREATE DATABASE {c};")
        sql(
            recipient,
            (ROOT / "migrations/consumer/inbox.sql").read_text()
            + f"""
            REVOKE ALL ON DATABASE {c} FROM PUBLIC;
            GRANT USAGE ON SCHEMA sink TO {c};
            GRANT SELECT,INSERT ON sink.inbox,sink.effect TO {c};
            """,
            c,
        )


def replicas(project, rows):
    """Reconcile actual volume entries and held versions, including the banned copy."""
    catalog = json.loads(
        sql(
            project,
            """
        SELECT json_object_agg(object_id, encode(sha,'hex')) FROM lib_replica
        WHERE store='disk' AND ver='1' AND state='held' AND kind='managed' AND retain_to='infinity';
    """,
        )
    )
    require(sorted(catalog.values()) == sorted(command(k)["sha"] for k in rows), "replica inventory")
    catalog["space"] = sha(rows["right"]["space"].encode())
    listing = (
        utility(
            project,
            "originals",
            "sh",
            "-ec",
            "cd /store; find . -mindepth 1 -maxdepth 1 -exec sha256sum -- {} +",
            capture_output=True,
        )
        .stdout.decode()
        .splitlines()
    )
    actual = {}
    for line in listing:
        digest, name = line.split("  ./", 1)
        actual[name] = digest
    require(actual == catalog, "file inventory")
    return sha(catalog)


def reconcile_catalog(project, rows, revoked=()):
    # Full set comparison in both directions, including the original source proof.
    actual = json.loads(
        sql(
            project,
            """
    SELECT json_agg(json_build_array(a.source,a.delivery_key,x.kind,x.object_key,x.occurrence,
      x.version_key,x.origin,r.version_no,r.acl,encode(r.sha,'hex'),b.bytes,
      a.source_proof->'ref',encode(a.request_sha,'hex'),x.doc,x.rev,h.snap,encode(s.reader,'hex'),
      s.state,s.inventory,s.expected,r.revoked,r.availability) ORDER BY a.delivery_key)
    FROM lib_acquisition a JOIN host_refs x ON x.rev=a.rev AND x.source=a.source
      JOIN lib_revision r ON (r.doc,r.rev)=(x.doc,x.rev) JOIN lib_blob b ON b.sha=r.sha
      JOIN lib_head h ON h.rev=r.rev JOIN lib_snapshot s ON (s.snap,s.rev)=(h.snap,h.rev);
    """,
        )
    )
    expected = []
    for key in sorted(rows):
        row, cmd = rows[key], command(key)
        ref = [cmd["external"][k] for k in ("kind", "object_key", "occurrence", "version_key")]
        expected.append(
            [
                "host",
                key,
                *ref,
                cmd["origin"],
                cmd["version_no"],
                cmd["acl"],
                cmd["sha"],
                cmd["bytes"],
                ref,
                row["request_sha"],
                row["doc"],
                row["rev"],
                row["snap"],
                row["reader"],
                "sealed",
                "complete",
                1,
                key in revoked,
                "held",
            ]
        )
    require(actual == expected, "catalog mismatch")
    blocks = json.loads(
        sql(
            project,
            """
        SELECT json_agg(json_build_array(snap,convert_from(body,'utf8')::json))
        FROM lib_block WHERE codec='json1' AND part='sheet1' AND n=0 AND sha256(body)=raw_sha;
    """,
        )
    )
    observations = {}
    for snap, block in blocks:
        (record,) = block.get("records", [block])
        observations[snap] = sha(record)
    require(observations == {row["snap"]: row["observation"] for row in rows.values()}, "stored rows")
    original_sha = replicas(project, rows)
    tables = (
        "lib_acquisition",
        "host_refs",
        "lib_revision",
        "lib_head",
        "lib_snapshot",
        "lib_part",
        "lib_block",
        "wrk_event WHERE kind='revision.added'",
        "lib_replica WHERE state='held'",
    )
    counts = sql(
        project,
        "SELECT " + ",".join(f"(SELECT count(*) FROM {t})" for t in tables),  # noqa: S608  # static table tuple
    )
    require(list(map(int, counts.split("|"))) == [len(rows)] * len(tables), "extra or missing object")
    return original_sha


def projection(project):
    result = sql(
        project,
        (MIGRATION / "replay.sql").read_text()  # noqa: S608  # shadow test SQL from trusted fixture
        + """
      SELECT c.pos,encode(sha256(convert_to(string_agg(to_jsonb(d)::text,chr(10) ORDER BY d.pos),
        'UTF8')),'hex') FROM shadow.cut c CROSS JOIN shadow.delta d
      GROUP BY c.pos HAVING min(d.pos)=1 AND count(*)=c.pos AND max(d.pos)=c.pos;
    """,
    )
    pos, digest = result.split("|")
    return {"position": int(pos), "projection": digest}


def deliveries(project):
    return json.loads(
        sql(
            project,
            """
      SELECT coalesce(json_agg(json_build_object('consumer',consumer,'eid',eid,'rev',rev,
        'kind',kind,'generation',head_generation,'ack',encode(ack,'hex')) ORDER BY consumer,eid),'[]')
      FROM wrk_delivery JOIN wrk_event USING(eid);
    """,
        )
    )


def apply(project, recipient, delivery, row, *, lose=False):
    c, eid = delivery["consumer"], delivery["eid"]
    require(c in CONSUMERS, "recipient")
    # No recipient gets an fs connection. The operator checks current applicability.
    result = sql(
        project,
        f"""
      PREPARE application(ident,ident) AS {APPLICATION}
      EXECUTE application(:'c',:'eid');
    """,
        c=c,
        eid=eid,
    )
    space, kind, epoch, proof, rev, snap, _, doc, gen, current, policy, _, source, _ = result.split("|")
    require(
        space == row["space"] and rev == row["rev"] and source == "host" and kind == delivery["kind"],
        "event binding",
    )
    if kind == "head.promoted":
        require(snap == row["snap"] and current == "t" and doc == row["doc"], "stale head")
        key, value = "head-" + doc, snap
    else:
        require(kind == "revision.revoked" and epoch == policy, "unexpected invalidation")
        key, value, gen = "invalidate-" + eid, kind, 1
    event = {
        "v": 1,
        "space": space,
        "eid": eid,
        "kind": kind,
        "epoch": int(epoch),
        "proof": sha([eid, c, list(bytes.fromhex(proof[2:]))]),
    }
    validate(event, EVENT)
    result = sql(
        recipient,
        f"""
      SET ROLE {c}; SET search_path=sink,pg_catalog;
      SELECT sink.apply(:'space',:'c',:'eid',decode(:'h','hex'),'applied',:'key',:'value',:'gen');
    """,
        c,
        c=c,
        space=space,
        eid=eid,
        h=sha(event),
        key=key,
        value=value,
        gen=gen,
    )
    require(result == "applied", "recipient outcome")
    ack = {"v": 1, "space": space, "eid": eid, "consumer": c, "outcome": result, "proof": sha(event)}
    validate(ack, ACK)
    if not lose:
        sql(
            project,
            "SET ROLE fs_coordinator; SELECT acknowledge(:'c',:'eid',decode(:'h','hex'));",
            c=c,
            eid=eid,
            h=sha(ack),
        )


def balance(project, recipient, rows, epoch):
    originals = reconcile_catalog(project, rows, ("left",) if epoch == 3 else ())
    effects = {}
    sent = deliveries(project)
    expected = {(r["rev"], "head.promoted") for r in rows.values()}
    if epoch == 3:
        expected.add((rows["left"]["rev"], "revision.revoked"))
    require(len(sent) == len(CONSUMERS) * len(expected), "unexpected recipient")
    for c in CONSUMERS:
        batch = [d for d in sent if d["consumer"] == c]
        require(
            len(batch) == len(expected) and {(d["rev"], d["kind"]) for d in batch} == expected,
            "delivery set",
        )
        inbox = json.loads(
            sql(
                recipient,
                """
          SELECT json_agg(json_build_array(space,consumer,eid,encode(event_sha,'hex'),outcome,
            logical_key,result_ref,gen) ORDER BY eid)
          FROM sink.inbox FULL JOIN sink.effect USING(space,consumer,eid);
        """,
                c,
            )
        )
        for d, (space, owner, eid, proof, outcome, key, ref, gen) in zip(batch, inbox, strict=True):
            ack = {
                "v": 1,
                "space": space,
                "eid": eid,
                "consumer": owner,
                "proof": proof,
                "outcome": outcome,
            }
            row = next(r for r in rows.values() if r["rev"] == d["rev"])
            require(
                space == row["space"]
                and c == owner
                and eid == d["eid"]
                and outcome == "applied"
                and d["ack"] == sha(ack),
                "ACK mismatch",
            )
            if d["kind"] == "head.promoted":
                require(
                    key == "head-" + row["doc"] and ref == row["snap"] and gen == d["generation"] and gen > 0,
                    "wrong projection",
                )
            else:
                require((key, ref, gen) == ("invalidate-" + eid, "revision.revoked", 1), "missing ban")
        effects[c] = len(inbox)
    require(sql(project, "SELECT epoch FROM lib_gate WHERE ready") == str(epoch), "policy cut")
    calls, charges, confirmed = map(
        int,
        sql(
            project,
            "SELECT (SELECT count(*) FROM wrk_attempt),"
            "(SELECT count(*) FROM wrk_ledger),"
            "(SELECT count(*) FROM wrk_verdict WHERE decision='confirmed')",
        ).split("|"),
    )
    require(not calls and not charges and not confirmed, "effect")
    return dict(
        **projection(project),
        epoch=epoch,
        effects=effects,
        acks=len(sent),
        calls=calls,
        charges=charges,
        confirmations=confirmed,
        delivery_sha=sha(sent),
        originals=originals,
    )
