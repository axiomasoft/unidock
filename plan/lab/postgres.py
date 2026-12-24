"""Local experiment only. Always start a private empty cluster with TCP disabled."""
from pathlib import Path
import subprocess as sp
import time

ROOT = Path(__file__).resolve().parents[1]
IMAGE = "postgres:19.0-trixie"


def check(value, expected):
    if value != expected:
        raise AssertionError((value, expected))


class Session:
    def __init__(self, container, db="postgres", stderr=None):
        self.proc = sp.Popen(["docker", "exec", "-i", container, "psql", "-h", "/tmp",
                              "-XqAt", "-v", "ON_ERROR_STOP=1", "-d", db],
                             stdin=sp.PIPE, stdout=sp.PIPE, stderr=stderr, text=True)

    def query(self, sql):
        self.proc.stdin.write(sql + "\n\\echo END\n")
        self.proc.stdin.flush()
        result = []
        for line in self.proc.stdout:
            if line.rstrip() == "END":
                return result
            result.append(line.rstrip())
        raise RuntimeError(sql[:140])

    def close(self):
        try:
            self.proc.stdin.close()
        except BrokenPipeError:
            pass
        try:
            self.proc.wait(timeout=10)
        except sp.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self.proc.stdout.close()


def concurrent(a, b, c, app):
    # Compare the report's high-water mark with pending deliveries on the same events.
    c.query("""
        INSERT INTO fs.workspace(space) VALUES ('a');
        INSERT INTO fs.document VALUES ('a','book');
        INSERT INTO fs.revision(space,rev,doc,version_no,availability,acl_ref)
            VALUES ('a',1,'book',1,'pending','example');
        INSERT INTO fs.snapshot(space,snap,rev,reader_spec,inventory,state)
            VALUES ('a',1,1,'r','partial','building');
        INSERT INTO fs.subscriber VALUES ('a','x',true),('a','y',true);
        CREATE TABLE ordering(seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            tx_xid xid8 DEFAULT pg_current_xact_id());
    """)

    def publish(session):
        return session.query("""
            WITH created AS (INSERT INTO ordering DEFAULT VALUES RETURNING seq),
            published AS (
                INSERT INTO fs.event(space,event_key,rev,snap,kind,policy_epoch,payload_ref)
                SELECT 'a',seq::text,1,1,'block.stored',1,'demo' FROM created
                RETURNING space,event_key
            )
            INSERT INTO fs.delivery(space,consumer,event_key)
                SELECT p.space,s.consumer,p.event_key FROM published p
                JOIN fs.subscriber s ON s.space=p.space WHERE s.active;
        """)

    def old_read(last):
        return c.query(f"""SELECT seq FROM ordering WHERE seq>{last}
                     AND tx_xid < pg_snapshot_xmin(pg_current_snapshot()) ORDER BY seq;""")

    def pending(client):
        return c.query(f"""SELECT event_key FROM fs.delivery WHERE space='a'
            AND consumer='{client}' AND ack_at IS NULL ORDER BY event_key;""")

    def apply(client, event):
        # Only constants and local synthetic integer labels enter this script.
        return app.query(f"""
            BEGIN;
            WITH taken AS (
                INSERT INTO consumer_demo.inbox(space,consumer,event_key,outcome)
                VALUES ('a','{client}','{event}','applied')
                ON CONFLICT DO NOTHING RETURNING space,consumer,event_key
            )
            INSERT INTO consumer_demo.effect SELECT *, 'ok' FROM taken RETURNING event_key;
            COMMIT;
        """)

    def ack(client, event):
        c.query(f"""UPDATE fs.delivery SET ack_at=now() WHERE space='a'
             AND consumer='{client}' AND event_key='{event}';""")

    for _ in range(3):
        c.query("TRUNCATE fs.delivery,fs.event,ordering RESTART IDENTITY;")
        app.query("TRUNCATE consumer_demo.effect,consumer_demo.inbox;")
        a.query("BEGIN; SELECT pg_current_xact_id();")
        b.query("BEGIN;")
        publish(b)
        publish(a)
        a.query("COMMIT;")
        check(old_read(0), ["2"])
        check(pending("x"), ["2"])
        check(apply("x", 2), ["2"])
        check(apply("x", 2), [])  # ACK was lost after COMMIT in the second DB.
        ack("x", 2)
        b.query("COMMIT;")
        check(old_read(2), [])
        check(old_read(0), ["1", "2"])
        a.query("BEGIN;")
        publish(a)
        a.query("ROLLBACK;")
        publish(a)
        check(pending("x"), ["1", "4"])
        check(pending("y"), ["1", "2", "4"])
        for client in ("x", "y"):
            for event in pending(client):
                check(apply(client, event), [event])
                ack(client, event)
            check(pending(client), [])
            check(app.query(f"""SELECT event_key FROM consumer_demo.effect
                        WHERE consumer='{client}' ORDER BY event_key;"""), ["1", "2", "4"])
    print("OK 3/3 expected omissions in report 10, two databases, both consumers applied 1,2,4 once")


def interrupted_batch(container, reader):
    # Report 11, test 3. Use a separate fixture with a fresh workspace.
    reader.query("""
        INSERT INTO fs.workspace(space) VALUES ('batch');
        INSERT INTO fs.document(space,doc) VALUES ('batch','book');
        INSERT INTO fs.revision(space,rev,doc,version_no,availability,acl_ref)
          VALUES ('batch',1,'book',1,'pending','example');
        INSERT INTO fs.snapshot(space,snap,rev,reader_spec,inventory,state)
          VALUES ('batch',1,1,'r','partial','building');
        INSERT INTO fs.part(space,snap,part_key,ordinal,kind,locator,status)
          VALUES ('batch',1,'p1',1,'sheet','{}','reading');
    """)
    insert = """
        INSERT INTO fs.block(space,snap,part_key,block_no,codec,raw_size,raw_sha,payload)
        SELECT 'batch',1,'p1',i,'raw',1,sha256(i::text::bytea),i::text::bytea
        FROM generate_series(1,{count}) AS i
        ON CONFLICT DO NOTHING;
    """
    inventory = """
        SELECT count(*), count(*) FILTER (WHERE raw_sha=sha256(payload)
            AND payload=block_no::text::bytea AND octet_length(payload)=raw_size)
        FROM fs.block WHERE space='batch';
    """
    writer = Session(container, stderr=sp.DEVNULL)
    try:
        pid = int(writer.query("SELECT pg_backend_pid();")[0])
        writer.query("BEGIN;" + insert.format(count=2))
        check(writer.query(inventory), ["2|2"])
        check(reader.query(f"SELECT pg_terminate_backend({pid},5000);"), ["t"])
    finally:
        writer.close()
    check(reader.query(inventory), ["0|0"])
    for _ in range(2):
        reader.query("BEGIN;" + insert.format(count=3) + "COMMIT;")
        check(reader.query(inventory), ["3|3"])
    print("OK interrupted batch: 2 uncommitted -> 0 visible -> 3 committed -> 3 after replay")


def main():
    container = sp.check_output([
        "docker", "run", "--pull=never", "--rm", "-d", "--network=none",
        "--read-only", "--tmpfs", "/tmp:rw,nosuid,nodev,size=512m",
        "--user", "postgres", "--entrypoint", "sh", IMAGE, "-ec",
        "initdb -D /tmp/pg --locale=C.UTF-8 -E UTF8 --auth-local=trust --auth-host=reject "
        "&& exec postgres -D /tmp/pg -k /tmp -c listen_addresses='' "
        "-c statement_timeout=10000 -c lock_timeout=3000"
    ], text=True).strip()
    sessions = []
    try:
        for _ in range(60):
            probe = sp.run(["docker", "exec", container, "pg_isready", "-qh", "/tmp"],
                           stderr=sp.DEVNULL)
            if probe.returncode == 0:
                break
            time.sleep(0.2)
        else:
            raise RuntimeError("Temporary PostgreSQL 19 did not start")
        for _ in range(3):
            sessions.append(Session(container))
        a, b, c = sessions
        check(c.query("SELECT current_setting('server_version_num')::int / 10000;"), ["19"])
        print("PostgreSQL", c.query("SHOW server_version;")[0])
        c.query("CREATE DATABASE recipient;")
        sessions.append(Session(container, "recipient"))
        app = sessions[-1]
        for sql in ("01-core.sql", "02-execution.sql"):
            c.query((ROOT / "sql" / sql).read_text())
        app.query((ROOT / "sql/03-consumer.sql").read_text())
        print("tables", c.query("SELECT count(*) FROM pg_tables WHERE schemaname='fs';")[0],
              "+", app.query("SELECT count(*) FROM pg_tables WHERE schemaname='consumer_demo';")[0])
        print(*c.query((ROOT / "lab/constraints.sql").read_text()))
        interrupted_batch(container, c)
        concurrent(a, b, c, app)
    finally:
        try:
            for session in sessions:
                session.close()
        finally:
            sp.run(["docker", "stop", "-t", "5", container], check=True, stdout=sp.DEVNULL)


if __name__ == "__main__":
    main()
