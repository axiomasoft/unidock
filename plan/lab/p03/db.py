"""Only the private, networkless PostgreSQL 19 container. No host database settings."""
import gzip, hashlib, io, json, os, sys, time, zipfile
import subprocess as sp
from pathlib import Path
from contextlib import contextmanager
import xml.etree.ElementTree as ET

sys.dont_write_bytecode = True
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from postgres import Session, IMAGE, check, ROOT
from corpus import PIN

SQL = ROOT/'sql/p03'

@contextmanager
def cluster():
    cid = sp.check_output([
        'docker','run','--rm','--pull=never','-d','--network=none','--read-only',
        '--tmpfs','/tmp:rw,nosuid,nodev,size=512m','--user','postgres','--entrypoint','sh',
        IMAGE,'-ec',"initdb -D /tmp/pg --locale=C.UTF-8 -E UTF8 --auth-local=trust --auth-host=reject "
        "&& exec postgres -D /tmp/pg -k /tmp -c listen_addresses='' -c statement_timeout=15000 -c lock_timeout=4000"
    ],text=True).strip()
    sessions=[]
    try:
        for i in range(90):
            if sp.run(['docker','exec',cid,'pg_isready','-qh','/tmp'],stderr=sp.DEVNULL).returncode==0:
                break
            time.sleep(.2)
        else:
            raise TimeoutError('container')
        sessions.append(Session(cid))
        a=sessions[0]
        a.query('CREATE DATABASE recipient;')
        sessions.extend([Session(cid), Session(cid,'recipient'), Session(cid,stderr=sp.DEVNULL)])
        yield sessions
    finally:
        for s in sessions: s.close()
        sp.run(['docker','stop','-t','5',cid],stdout=sp.DEVNULL,check=True)

def book(root):
    manifest=(root/'manifest.json').read_bytes()
    check(hashlib.sha256(manifest).hexdigest(),PIN)
    x=next(f for f in json.loads(manifest)['fixtures'] if f['code']=='MIX-XLSX-001')
    path=(root/x['source_path']).resolve()
    check(path.is_relative_to(root.resolve()),True)
    h=hashlib.sha256()
    data=io.BytesIO()
    with gzip.open(path) as file:
        while buf:=file.read(512):
            if data.tell()+len(buf)>x['size_bytes']: raise ValueError('limit')
            h.update(buf)
            data.write(buf)
    check(h.hexdigest(),x['sha256'])
    with zipfile.ZipFile(data) as z:
        page=ET.fromstring(z.read('xl/worksheets/sheet1.xml'))
        cells={el.get('r'):[el.findtext('{*}f'),el.findtext('{*}v')] for el in page.findall('.//{*}c')}
    check([cells[k] for k in ('D3','E3','F3')],[[None,'5'],[None,'120'],['D3*E3','600']])
    check(data.getbuffer().nbytes,x['size_bytes'])
    return h.hexdigest(), data.getbuffer().nbytes, json.dumps(cells,sort_keys=True).encode().hex()

def reject(sql,reason):
    return f"""DO $$ BEGIN BEGIN {sql}; EXCEPTION WHEN OTHERS THEN
       IF position('{reason}' IN SQLERRM)>0 THEN RETURN; END IF; RAISE; END;
       RAISE EXCEPTION 'expected failure'; END $$;"""

def run(root):
    sha,size,hexdata=book(root)
    with cluster() as (a,b,app,doomed):
        q=a.query
        print(q("SHOW server_version;"))
        for path in sorted(SQL.glob('0[1-4]*sql')): q(path.read_text())
        q((SQL/'06-operations.sql').read_text())
        app.query((SQL/'05-consumer.sql').read_text())
        for s in [a,b,doomed]: s.query('SET search_path=fs,pg_catalog; SET ROLE fs_coordinator;')
        app.query('SET search_path=sink,pg_catalog;')
        print('tables',q("select count(*) from pg_tables where schemaname='fs';"),'+ sink',app.query("select count(*) from pg_tables where schemaname='sink';"))
        q('RESET ROLE;')
        q("""CREATE FUNCTION h(text) RETURNS bytea LANGUAGE sql AS 'SELECT sha256(convert_to($1,''UTF8''))';
        INSERT INTO gate(space,epoch,ready,watermark) VALUES('00000000-0000-0000-0000-000000000001',1,true,'w1');
        SELECT subscribe('x'); SELECT subscribe('y');
        INSERT INTO handler VALUES(h('r'),'xml','1','reader','{}','enabled'),
          (h('p'),'questions','1','profile','{}','enabled'),(h('c'),'mock','1','executor','{}','enabled');""")
        q('GRANT EXECUTE ON FUNCTION h(text) TO fs_coordinator; SET ROLE fs_coordinator;')
        q((SQL/'07-statements.sql').read_text())
        def receive(k,r,d,par="NULL",idx='NULL',fp="h('file')",data=None):
            data=data or f"decode('{sha}','hex')"
            return f"""SELECT receive(1,'lab','{k}',{fp},'{r}','{d}',1,{par},{idx},'acl',{data},{size},
              'toy','{d}','v1','infinity','{{}}')"""
        for r in ['archive','direct']:
            check(q(receive(r,r,r,data="h('archive')" if r=='archive' else None)+';'),[r])
        child=receive('inside','child','book',"'archive'",0)
        check(q(child+';'+child+';'),['child','child'])
        q(reject("PERFORM "+child[7:].replace("h('file')","h('other')"),'request conflict'))
        check(q(receive('alias','new','book',"'archive'",0)+';'),['child'])
        q(reject("UPDATE revision SET acl='other' WHERE rev='archive'",'identity'))
        q(reject("""INSERT INTO revision(rev,doc,version_no,parent,entry_no,depth,acl,availability,reason,retain_to)
        VALUES('a','book',2,'b',2,1,'p','missing','err','infinity'),('b','book',3,'a',2,2,'p','missing','err','infinity')""",'foreign key'))
        q("""INSERT INTO snapshot(snap,rev,reader,build_key,state,inventory) VALUES('s','child',h('r'),h('s'),'building','unknown');
        INSERT INTO part(snap,part,ordinal,locator,acl,state) VALUES('s','sheet1',0,'{}','visible','pending');
        INSERT INTO job(job,snap,part,stage,work_sha,epoch,state) VALUES('read','s','sheet1','read',h('xml'),1,'ready');""")
        check(q("SELECT fence FROM claim(1,'w',60);"),['1'])
        put=f"""SELECT put(1,'read','w',1,0,'json1',{len(hexdata)//2},sha256(decode('{hexdata}','hex')),decode('{hexdata}','hex'),
         '{{}}','{{"row3":{{"row":3}}}}')"""
        pid=doomed.query('SELECT pg_backend_pid();')[0]
        doomed.query("BEGIN;"+put+';')
        check(q(f"RESET ROLE; SELECT pg_terminate_backend({int(pid)},5000); SET ROLE fs_coordinator;"),['t'])
        check(q('SELECT count(*) FROM block;'),['0'])
        q("UPDATE job SET expires=clock_timestamp()-interval '1 second' WHERE job='read';")
        q(reject('PERFORM '+put[7:],'lease lost'))
        q("SELECT reap('read',h('reap'));")
        check(q("SELECT fence FROM claim(1,'w',60);"),['2'])
        put=put.replace("'w',1,0","'w',2,0")
        eid=q(put+';')[0]
        check(q(put+';'),[eid])
        q(reject('PERFORM '+put[7:].replace('"row":3','"row":4'),'block conflict'))
        q(reject("PERFORM finish_part(1,'read','w',2,2,'stored',NULL,h('part'))",'incomplete blocks'))
        q("""SELECT finish_part(1,'read','w',2,1,'stored',NULL,h('part'));
          SELECT seal(1,'s',h('manifest'),h('inventory'),1,'fixture_subset');
          SELECT promote(1,'child','s',NULL);""")
        check(q("""SELECT convert_from(body,'UTF8')::jsonb->'F3'->>1 FROM block JOIN anchor USING(snap,part,n)
         WHERE snap='s' AND ref='row3' AND sha256(body)=raw_sha;"""),['600'])
        q(reject("UPDATE block SET body='fake'",'permission denied'))
        q(reject("INSERT INTO anchor VALUES('s','new','sheet1',0,'{}')",'sealed'))
        print('OK ingest, alias, collision, cycle, interrupted block, old lease, replay, seal, F3')
        q((Path(__file__).with_name('scenarios.sql')).read_text())
        print('OK single head event, reject missing block event, reject repacked target, scan closed, index, 1200 parts, missing revision, two snapshots, late subscriber')
        # Проверяем, что второй исполнитель не заберёт ту же строку.
        q("BEGIN;")
        check(q("SELECT job FROM claim(1,'agent',120);"),['agent'])
        check(b.query("SELECT job FROM claim(1,'another',120);"),[])
        q("COMMIT;")
        reserve="reserve(1,'agent','agent',1,'a',h('c'),'fake','k',h('pkt'),'mock','cash',100,'infinity')"
        q(reject("PERFORM "+reserve.replace("100,","101,"),'budget'))
        q(f"SELECT {reserve};SELECT arm(1,'agent','agent',1,'a');")
        q(reject("PERFORM arm(1,'agent','agent',1,'a')",'lease lost'))
        q("SELECT observe('a',h('timeout'),'unknown','{}');")
        q(reject("PERFORM close_bill('a',h('x'),NULL)",'no proof'))
        check(q("SELECT remaining,transport,funding FROM wallet,attempt;"),['0|unknown|frozen'])
        # Подписчики независимо фиксируют одно и то же событие. X потерял ACK.
        for client in ('x','y'):
            sql=f"""SELECT apply('00000000-0000-0000-0000-000000000001','{client}','{eid}',
            sha256('event'::bytea),'applied','s#F3','ref');"""
            check(app.query(sql),['applied'])
            if client=='x': check(app.query(sql),['applied'])
            q(f"SELECT acknowledge('{client}','{eid}',h('ok'));")
        check(app.query("SELECT count(*) FROM effect;"),['2'])
        check(q(f"SELECT consumer FROM delivery WHERE ack IS NULL AND eid='{eid}';"),['late'])
        q("SELECT revoke_path(1,'archive','ops','w2',h('deny'));")
        check(q("SELECT path_ok('child'), path_ok('direct');"),['f|t'])
        q("SELECT observe('a',h('received'),'received','{}','id',h('remote'),'mock',h('output'));")
        q(reject("PERFORM decide(1,'agent','a','accepted','out',h('done'))",'stale policy'))
        q("""SELECT decide(2,'agent','a','denied',NULL,h('deny'));
          SELECT close_bill('a',h('invoice'),1); SELECT close_bill('a',h('invoice'),1);""")
        check(q("SELECT remaining,validation,output_ref IS NULL,(SELECT sum(delta) FROM ledger) FROM wallet,attempt;"),['99|denied|t|-1'])
        check(q("SELECT count(*) FROM candidate;"),['0'])
        q(reject("PERFORM close_bill('a',h('invoice'),2)",'billing conflict'))
        print('OK claim, budget, unknown, no resend, late receipt, revoke, independent path, 1 debit, lost ACK')
        q(Path(__file__).with_name('positive.sql').read_text())
        q(reject("INSERT INTO observation(attempt,proof,kind,facts) VALUES('a2',h('repeat'),'call.armed','{}')","once_per_step"))
        print('OK positive candidate, missing outcome, context rejection, scratch accounting, local resume, confirmed, reject second call step')
        check(q("EXECUTE hits(1,'sample',NULL,NULL,NULL,10);"),[])
        q(Path(__file__).with_name('statements.sql').read_text())
        check(q("SELECT name FROM pg_prepared_statements WHERE generic_plans+custom_plans=0;"),[])
        check(q("SELECT count(*) FROM pg_prepared_statements;"),['45'])
        check(q("SELECT epoch,path_ok('direct') FROM gate;"),['2|t'])
        q('BEGIN;SELECT guard(2);')
        b.query("SET lock_timeout=150;"+reject("PERFORM revoke_path(2,'direct','ops','w3',h('revoke'))","lock timeout"))
        q('COMMIT;')
        b.query("SELECT revoke_path(2,'direct','ops','w3',h('revoke'));")
        q(reject('PERFORM guard(2)','stale policy'))
        print('OK 45/45 prepared statements executed, gate serialized revoke, stale epoch rejected')
if __name__=='__main__':
    run(Path(sys.argv[1]))
