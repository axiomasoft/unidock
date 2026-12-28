"""Install P04 bench only on a fresh no-network test cluster. No document bodies."""

import os
import subprocess
from pathlib import Path

from adapters.wire import require, sha, strict
from tests.cluster import isolated
from tools.eval.study import ROOT, schedule


def reconcile(folder, manifest, versions, gold):
    socket = Path(os.environ["FS_SOCKET"]).resolve()
    require(
        isolated(socket),
        "isolated PG required",
    )
    command = [
        "psql",
        "-XqAt",
        "-v",
        "ON_ERROR_STOP=1",
        "-h",
        str(socket),
        "-U",
        "postgres",
        "-d",
        "fs",
    ]

    def sql(text):
        return subprocess.run(  # noqa: S603
            command,
            input=text,
            text=True,
            check=True,
            capture_output=False,
            stdout=subprocess.PIPE,
            env={"PATH": "/usr/bin:/bin"},
        ).stdout.strip()

    require(sql("SELECT count(*) FROM fs.lib_gate;") == "0", "not disposable")
    sql((ROOT / "tests/integration/sql/benchmark.sql").read_text())
    routes = [sha(r) for r in manifest["routes"]]
    sources = [r["sha"] for r in manifest["sources"]]
    study = sha(manifest)
    slots = list(schedule(manifest))

    def hashes(items):
        return "ARRAY[" + ",".join(f"decode('{i}','hex')::fs.digest" for i in items) + "]"

    statement = f"""SET ROLE fs_evaluator;
        INSERT INTO bench.study VALUES(decode('{study}','hex'),{hashes(sources)},{hashes(routes)},
        1,decode('{sha(manifest["protocol"])}','hex'),'synthetic') ON CONFLICT DO NOTHING;
        SELECT count(*) FROM bench.matrix WHERE status='pending';"""  # noqa: S608  # trusted sha hashes
    for _ in range(2):
        require(int(sql(statement)) == len(slots), "matrix")
    rows = []
    for key, source, route, rep in slots:
        raw = (folder / key).read_bytes()
        reply = strict(raw)
        rows.append(
            [
                key,
                source["sha"],
                sha(route),
                str(rep),
                reply["status"],
                sha(raw),
                sha(reply["answer"]) if reply["answer"] is not None else "-",
                sha(reply["identity"]) if reply["identity"] else "-",
            ]
        )

    def copy(data):
        require(
            all(all(x and x.isascii() and (x.isalnum() or x == "-") for x in row) for row in data),
            "copy",
        )
        return "\n".join("\t".join(row) for row in data) + "\n\\.\n"

    # Synthetic run bindings live only in this test DB. No false claim of production ingest.
    sql(
        """BEGIN;
    SET LOCAL search_path=fs,pg_catalog;
    CREATE TEMP TABLE slot(k text,src text,r text,n int,status text,trace text,answer text,identity text);
    COPY slot FROM STDIN;
    """.rstrip()  # noqa: S608  # integration test SQL with validated copy() rows
        + "\n"
        + copy(rows)
        + """
    INSERT INTO lib_gate(space,epoch,ready,watermark) VALUES(uuidv7(),1,true,'simulation');
    INSERT INTO lib_handler SELECT DISTINCT decode(r,'hex'),'trial',r,'profile','{}'::jsonb,'enabled' FROM slot;
    INSERT INTO lib_handler VALUES(sha256('trial'),'trial','reader','reader','{}','enabled');
    INSERT INTO lib_blob SELECT DISTINCT decode(src,'hex'),0 FROM slot;
    INSERT INTO lib_document SELECT DISTINCT src FROM slot;
    INSERT INTO lib_revision(rev,doc,version_no,depth,acl,sha,availability,retain_to)
        SELECT doc,doc,1,0,'synthetic',decode(doc,'hex'),'held','infinity' FROM lib_document;
    INSERT INTO lib_replica SELECT 'trial',rev,'1',sha,'managed',now(),'infinity','held' FROM lib_revision;
    INSERT INTO lib_snapshot(snap,rev,reader,build_key,state,inventory)
        SELECT doc,doc,sha256('trial'),decode(doc,'hex'),'building','unknown' FROM lib_document;
    UPDATE lib_snapshot SET state='sealed',inventory='complete',expected=0,manifest=build_key,inventory_proof=build_key;
    INSERT INTO wrk_run SELECT k,src,'synthetic',decode(r,'hex'),decode(k,'hex'),decode(trace,'hex'),
        jsonb_build_object('mock',true),1,CASE WHEN status='ok' THEN 'complete' ELSE 'partial' END
        FROM slot WHERE status IN ('ok','partial');
    GRANT SELECT ON slot TO fs_evaluator;
    SET LOCAL ROLE fs_evaluator;
    INSERT INTO bench.result SELECT study,decode(src,'hex'),decode(r,'hex'),n,status,
        CASE WHEN status IN ('ok','partial') THEN k END,decode(trace,'hex'),decode(nullif(answer,'-'),'hex'),
        decode(nullif(identity,'-'),'hex') FROM slot CROSS JOIN bench.study;
    COMMIT;"""
    )
    for scoring, results in versions:
        grades = []
        for r in results:
            v = r["result"]
            verdict = (
                "unscorable" if v["mask"] else ("unsafe" if v["critical"] else ("exact" if v["exact"] else "loss"))
            )
            grades.append([r["trace"], sha(gold[r["source"]]), verdict, sha(v)])
        check = sql(
            """BEGIN;
            CREATE TEMP TABLE grade(t text,g text,v text,d text);
            COPY grade FROM STDIN;
            """.rstrip()  # noqa: S608  # integration test SQL with trusted sha hashes
            + "\n"
            + copy(grades)
            + f"""
            GRANT SELECT ON grade TO fs_evaluator;
            SET LOCAL ROLE fs_evaluator;
            INSERT INTO bench.score SELECT study,source,route,rep,decode('{scoring}','hex'),
              decode(g,'hex'),v,decode(d,'hex') FROM bench.result JOIN grade ON trace=decode(t,'hex');
            SELECT count(*),count(s.verdict),count(*) FILTER(WHERE m.status='pending')
            FROM bench.matrix m LEFT JOIN bench.score s ON (m.study,m.source,m.route,m.rep)=
            (s.study,s.source,s.route,s.rep) AND s.scoring=decode('{scoring}','hex');
            COMMIT;"""  # noqa: S608  # integration test SQL with trusted sha hashes
        )
        require(check == f"{len(slots)}|{len(slots)}|0", "unscored")
        print("PG19", scoring, check)
