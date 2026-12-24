"""Private PostgreSQL 19 only. Simulates storage acknowledgements. No file removal."""
import sys
from pathlib import Path
sys.dont_write_bytecode=True
lab=Path(__file__).resolve().parent
sys.path.insert(0,str(lab.parent/'p03'))
from db import cluster, reject, check, SQL

def run():
    with cluster() as (a,b,_,__):
        q=a.query
        print(q("SHOW server_version;"))
        for glob in ('0[1-4]*sql','06*sql'):
            for path in sorted(SQL.glob(glob)):q(path.read_text())
        q((SQL.parent/'p031/08-policy.sql').read_text())
        q("""SET search_path=fs,pg_catalog;
          CREATE FUNCTION h(text) RETURNS bytea LANGUAGE sql AS $$SELECT sha256(convert_to($1,'UTF8'))$$;""")
        q("""GRANT EXECUTE ON FUNCTION h(text) TO fs_coordinator;
           INSERT INTO gate(space,epoch,ready,watermark) VALUES(uuidv7(),1,true,'w');
           SET ROLE fs_coordinator;
           INSERT INTO policy_version VALUES(h('A'),h('cfg'),NULL,'{}','admin');
           UPDATE gate SET policy_sha=h('A');
           INSERT INTO handler VALUES(h('r'),'pdf','1','reader','{}','enabled');
           SELECT subscribe('sink');
           INSERT INTO blob(sha,bytes) VALUES(h('file'),100);
           INSERT INTO replica VALUES('vol','object','v1',h('file'),'managed',now()-interval '31 days',now()-interval '1 day','held'),
             ('silo','external','v1',h('file'),'pin',now()-interval '31 days',now()-interval '1 day','held');
           INSERT INTO document VALUES('d'),('d2');
           INSERT INTO revision(rev,doc,version_no,depth,acl,sha,availability,retain_to)
            SELECT 'v'||n,'d'||CASE WHEN n=1 THEN '' ELSE '2' END,1,0,'ok',h('file'),'held',now()-interval '1 day'
            FROM generate_series(1,2) n;
           INSERT INTO acquisition(source,delivery_key,request_sha,rev,source_proof)
            VALUES('x','k',h('one'),'v1','{}'),('y','k',h('two'),'v2','{}'),('z','k',h('alias'),'v2','{}');
           INSERT INTO snapshot(snap,rev,reader,build_key,state,inventory)
            SELECT s,rev,h('r'),h(s),'building','unknown' FROM
            (VALUES('old','v1'),('new','v1'),('alias','v2')) t(s,rev);
           INSERT INTO part(snap,part,ordinal,locator,acl,state,blocks,reason,proof)
            SELECT snap,'test',0,'{}','ok','empty',0,'fixture',h('empty') FROM snapshot;
           SELECT seal(1,snap,h(snap),h('inventory'),1) FROM snapshot;
           SELECT promote(1,'v1','old',NULL);
           SELECT promote(1,'v2','alias',NULL);
           INSERT INTO influence VALUES('old','page317','ocr','pixel'),('old','ocr','number','text'),
             ('old','note492','number','unit'),('old','number','client:total','input'),
             ('old','page5','client:schedule','input'),('old','number','index:317','text');
        """)
        b.query("SET search_path=fs,pg_catalog; SET ROLE fs_coordinator; SET lock_timeout=150;")
        print('tables',q("SELECT count(*) FROM pg_tables WHERE schemaname='fs';"))
        arm="arm_retirement(1,h('A'),'t','vol','object','v1',h('ticket'))"
        q(reject('PERFORM '+arm,'incomplete release'))
        q(reject("PERFORM "+arm.replace("'vol','object'","'silo','external'"),'protected replica'))
        q(reject("UPDATE replica SET state='retiring' WHERE store='vol'",'ticket required'))
        vote="""INSERT INTO release_vote SELECT source,delivery_key,h('A'),1,head.snap,
            now()-interval '1 hour',now()+interval '1 day',h('proof') FROM acquisition JOIN head USING(rev)"""
        q(vote+" WHERE source<>'z';")
        q(reject('PERFORM '+arm,'incomplete release'))
        q(vote+" WHERE source='z';")
        q("UPDATE release_vote SET withdrawn=h('stop') WHERE source='z';")
        q(reject("UPDATE release_vote SET withdrawn=NULL WHERE source='z'",'vote closed'))
        q(reject('PERFORM '+arm,'incomplete release'))
        q(vote.replace("h('proof')","h('next')")+" WHERE source='z';")
        q("SELECT keep_source(1,'case',h('file'),'actor','verification',h('claim'));")
        q(reject('PERFORM '+arm,'held'))
        q("SELECT release_hold(1,'case','actor',h('release'));")
        check(q("SELECT count(*) FROM release_vote WHERE withdrawn IS NULL;"),['0'])
        q(vote.replace("h('proof')","h('held-review')")+";")
        issue="report_issue(1,'i','x','k','old','ocr','ocr',h('case'))"
        check(q('SELECT '+issue+';SELECT '+issue.replace("'i'","'ii'")+';'),['i','i'])
        q(reject('PERFORM '+issue.replace("h('case')","h('changed')"),'issue conflict'))
        check(q("SELECT node FROM invalid_output ORDER BY node;"),['client:total','index:317','number','ocr'])
        check(q("SELECT count(*) FROM release_vote WHERE withdrawn IS NULL;"),['0'])
        q(vote.replace("h('proof')","h('re-eval')")+";")
        q(reject('PERFORM '+arm,'incomplete release'))
        print('OK default retain, reject external pin, one missing vote, active hold, open finding, duplicate and conflict')
        q(reject("INSERT INTO influence VALUES('old','number','new:sum','input')",'tainted input'))
        print('OK ticket required, withdrawal monotone, reject new dependency on stale value')
        fix="resolve_issue(1,'i','fixed','new',h('ok'))"
        q(reject("PERFORM "+fix.replace("'new'","'old'"),'unverified replacement'))
        q("BEGIN; SELECT "+fix+"; ROLLBACK;")
        check(q("SELECT snap FROM head WHERE rev='v1';"),['old'])
        q("BEGIN; SELECT report_issue(1,'ii','x','k2','old','page317','reader',h('second'));")
        q(reject("PERFORM "+fix,'other finding'))
        grouped="resolve_layers(1,'old',ARRAY['i','ii']::ident[],'new',h('pair'))"
        q(reject("PERFORM "+grouped.replace("'i','ii'","'i','i'"),'bad group'))
        q("SELECT "+grouped+"; SELECT "+grouped+";")
        check(q("SELECT count(*) FROM finding WHERE state='fixed';"),['2'])
        q(reject("PERFORM promote(1,'v1','old','new')",'invalid destination'))
        q("ROLLBACK;")
        print('OK simultaneous defects require single verified promotion, replay stable, rollback to disputed head rejected')
        q("SELECT "+fix+"; SELECT "+fix+";")
        check(q("SELECT snap FROM head WHERE rev='v1';"),['new'])
        check(q("SELECT count(*) FROM quality_change JOIN delivery USING(eid);"),['2'])
        check(q("SELECT count(*) FROM invalid_output WHERE snap='old';"),['4'])
        q(reject('PERFORM '+arm,'incomplete release'))
        check(q("SELECT count(*) FROM release_vote WHERE withdrawn IS NULL;"),['0'])
        q("""SELECT report_issue(1,'j','y','k','new','client:price','consumer',h('other'));
             SELECT resolve_issue(1,'j','fixed',NULL,h('recalculated'));
        """)
        check(q("SELECT snap FROM head WHERE rev='v1';"),['new'])
        check(q("SELECT count(*) FROM invalid_output WHERE snap='new';"),['1'])
        print('OK OCR affects 4 nodes, schedule excluded, rollback, single promotion, old votes stale, consumer-only fix')
        q("BEGIN;UPDATE gate SET epoch=2;")
        q(reject("PERFORM "+arm,'stale policy'))
        q("COMMIT;")
        arm=arm.replace('(1,','(2,')
        q(reject('PERFORM '+arm,'incomplete release'))
        q(vote.replace("h('A'),1","h('A'),2")+";")
        q("BEGIN;")
        check(q("SELECT "+arm+";"),['t'])
        b.query(reject("PERFORM keep_source(2,'late',h('file'),'operator','test',h('proof'))",'lock timeout'))
        q('COMMIT;')
        check(q("SELECT "+arm+";"),['f'])
        check(q("SELECT state FROM replica WHERE store='vol';"),['retiring'])
        q("SELECT finish_retirement('t',h('done'));SELECT finish_retirement('t',h('done'));")
        q(reject("PERFORM finish_retirement('t',h('other'))",'proof conflict'))
        check(q("SELECT store,state FROM replica ORDER BY store;"),['silo|held','vol|removed'])
        print('OK generation invalidation, gate serialized hold, unknown -> inspect only, single receipt, external pin untouched')
if __name__=='__main__':run()
