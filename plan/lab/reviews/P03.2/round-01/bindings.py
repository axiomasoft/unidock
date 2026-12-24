"""Small synthetic PG19 schedules. Only existing disposable cluster helper, no host."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys,time
sys.dont_write_bytecode=True
lab=Path(__file__).resolve().parents[3]
sys.path.insert(0,str(lab/'p032'))
from stream import response,command,encode,digest,msg,cluster,SQL,check,reject

# Only fixture constants, never external SQL inputs. Same physical bytes for all.
def request(k,occ='slot-A',parent='51',ordinal=3,src='lab',ver='99',num=1):
    x=dict(msg,delivery_key=k,version_no=num,
           external=dict(msg['external'],version_key=ver,occurrence=occ),
           origin=[dict(msg['origin'][0],version=parent,ordinal=ordinal)])
    command.validate(x)
    fp=digest(encode(['host-ingest/1',src,x]))
    args=f"'{src}','{k}'"
    sha=f"decode('{fp}','hex')"
    proof=encode(dict(ref=['document','0042',occ,ver],origin=x['origin'])).hex()
    def sql(d,r,bound=True):
        call=f"""receive(1,{args},{sha},'{r}','{d}',{num},NULL,NULL,'acl',
          decode('{x['sha']}','hex'),{x['bytes']},'local','file','v','infinity',
          convert_from(decode('{proof}','hex'),'UTF8')::jsonb)"""
        if bound:return f"bind_received(1,{args},{call},'document','0042','{occ}','{ver}')"
        return call
    return sql,f'host_status(1,{args},{sha})'
def wire():
    # Boundaries between syntax/schema and required coordinator checks.
    for field in ('url','handle','path','source'):
        check(command.is_valid(dict(msg,**{field:'x'})),False)
    for payload in [dict(msg,origin=[]),dict(msg,origin=msg['origin']*2),
              dict(msg,external=dict(msg['external'],occurrence='direct')),
              dict(msg,version_no=1.0)]:
        command.validate(payload)
    response.validate(dict(v=1,id='id',status='ok',retry='none',error=None,epoch=1,data={'state':'accepted'}))
    check(encode(dict(msg,version_no=1.0))!=encode(msg),True)
    print('wire: 4 forbidden fields rejected; 3 invalid origins, integral float and incomplete acceptance pass schema alone')

def main(a,b,observer):
    q=a.query
    print(q("SHOW server_version; SHOW transaction_isolation;"))
    for glob in ('0[1-4]*sql','06*sql'):
        for p in sorted(SQL.glob(glob)):q(p.read_text())
    for name in ('p031/08-policy.sql','p032/10-host.sql'):q((SQL.parent/name).read_text())
    q("SET search_path=fs,pg_catalog; INSERT INTO gate(space,epoch,ready,watermark) VALUES(uuidv7(),1,true,'w'); SELECT subscribe('sink');")
    for sess in (a,b):sess.query('SET search_path=fs,pg_catalog; SET ROLE fs_coordinator;')
    pid=b.query('SELECT pg_backend_pid();')[0]
    # Compare one statement with a fresh lookup AFTER the waiting statement.
    one,status=request('one')
    second,_=request('two',ver='100',num=2)
    lock="SELECT epoch FROM gate WHERE ready AND epoch=1 FOR UPDATE"
    lookup="SELECT doc FROM external_document WHERE (source,kind,object_key,occurrence)=('lab','document','0042','slot-A')"
    check(b.query(f"SELECT {status} IS NULL;"),['t'])
    check(q("BEGIN;"+lock+";"+lookup+";"),['1'])
    check(q("SELECT "+one('d','r')+";"),['r'])
    check(b.query("BEGIN;"+lookup+";"),[])
    with ThreadPoolExecutor(1) as pool:
        f=pool.submit(b.query,f"WITH g AS MATERIALIZED ({lock}) SELECT epoch,coalesce(({lookup}),'absent') FROM g;")
        for _ in range(150):
            if observer.query(f"SELECT cardinality(pg_blocking_pids({int(pid)}))>0;")==['t']:break
            time.sleep(.01)
        else:raise AssertionError('no lock wait')
        q("COMMIT;")
        check(f.result(timeout=5),['1|absent'])
    check(b.query(lookup+';'),['d'])
    b.query(reject('PERFORM '+second('stale','r2'),'external document conflict'))
    check(b.query("SELECT count(*) FROM revision WHERE rev='r2'; SELECT count(*) FROM event WHERE rev='r2';"),['0','0'])
    check(b.query('SELECT '+one('stale','alias')+'; SELECT '+second('d','r2')+'; COMMIT;'),['r','r2'])
    check(q("SELECT count(*) FROM document; SELECT count(*) FROM revision; SELECT count(*) FROM event;"),['1','2','2'])
    print('wait confirmed; same-statement map absent; next statement d; stale doc rolled back; duplicate+v2 => 1 doc, 2 revisions/events')
    # A second race, same command on two sessions after an absent result.
    concurrent,poll=request('dupe','new',ordinal=7)
    check(b.query(f'SELECT {poll} IS NULL;'),['t'])
    check(q('BEGIN;'+lock+'; SELECT '+concurrent('newdoc','newrev')+';'),['1','newrev'])
    with ThreadPoolExecutor(1) as pool:
        f=pool.submit(b.query,'BEGIN;'+lock+';')
        for _ in range(150):
            if observer.query(f"SELECT cardinality(pg_blocking_pids({int(pid)}))>0;")==['t']:break
            time.sleep(.01)
        else:raise AssertionError('no lock wait')
        q("COMMIT;")
        check(f.result(timeout=5),['1'])
    check(b.query("SELECT doc FROM external_document WHERE occurrence='new';"),['newdoc'])
    check(b.query('SELECT '+concurrent('newdoc','wouldbe')+'; COMMIT; SELECT '+poll+';'),['newrev','newrev'])
    check(q("""SELECT count(*) FROM event JOIN acquisition USING(rev) JOIN host_refs USING(rev,source)
             WHERE delivery_key='dupe'; SELECT count(*) FROM revision WHERE rev='wouldbe';"""),['1','0'])
    print('concurrent identical command after absent: wait confirmed, same receipt, 1 joined event, no second revision')
    # Third version_key colliding with existing version_no and bytes.
    other,_=request('badNo',ver='101',num=2)
    q(reject('PERFORM '+other('d','r3'),'external version conflict'))
    check(q("SELECT count(*) FROM acquisition WHERE delivery_key='badNo';"),['0'])
    print('colliding external version_no rejected at bind, acquisition rollback')
    # Two indistinguishable display names (not sent), reused version in new parent and other source.
    for req,d,r in [(request('sibling','slot-B',ordinal=4),'s','rs'),
                     (request('move','slot-C','52'),'m','rm'),
                     (request('one',src='other'),'o','ro')]:
        call,st=req
        check(q('SELECT '+call(d,r)+'; SELECT '+st+';'),[r,r])
    check(q("""SELECT count(*),count(DISTINCT r.sha),count(r.parent),count(DISTINCT v.source)
        FROM host_refs v JOIN revision r USING(doc,rev) JOIN acquisition a USING(source,rev)
        WHERE v.occurrence<>'new' AND a.source_proof->'ref'=jsonb_build_array(v.kind,v.object_key,v.occurrence,v.version_key);"""),['5|1|0|2'])
    check(q("SELECT rev FROM host_refs WHERE source='lab' AND object_key='0042' AND kind='document' AND occurrence='slot-C' AND version_key='99';"),['rm'])
    print('roundtrip 5 typed bindings, 1 SHA, 0 parents, 2 sources; old path locally open after new parent')
    # Model lost storage with metadata only, rollback afterwards.
    check(q(f"""BEGIN; UPDATE replica SET state='lost';
        SELECT path_ok('r'),{status},(SELECT count(*) FROM replica WHERE state='held'); ROLLBACK;"""),['t|r|0'])
    print('all replicas marked lost: path_ok true, status accepted, 0 held')
    # Counterexample deliberately omitting coordinator cross-command checks.
    changed,st=request('different',parent='52')
    check(q('BEGIN; SELECT '+changed('d','candidate')+'; SELECT '+st+';'),['r','r'])
    check(q("""SELECT count(DISTINCT source_proof->'origin'),count(DISTINCT request_sha)
      FROM acquisition WHERE rev='r'; SELECT count(*) FROM event WHERE rev='r'; ROLLBACK;"""),['2|2','1'])
    print('without origin comparison: 2 proofs for same rev accepted under distinct commands, 1 event (rolled back)')
    # Skip bind entirely, commit a real event and fanout, test recovery.
    skip,missing=request('skip','slot-D',ordinal=5)
    check(q('BEGIN; SELECT '+skip('u','ru',False)+'; COMMIT;'),['ru'])
    check(b.query("""SELECT count(*) FROM event e JOIN delivery USING(eid) LEFT JOIN host_refs h ON h.rev=e.rev
                WHERE e.rev='ru' AND h.rev IS NULL AND e.kind='revision.added';"""),['1'])
    b.query(reject('PERFORM '+missing,'binding missing'))
    print('committed receive alone: 1 unbound event with delivery visible in second session; status binding missing')
    q("SELECT revoke_path(1,'r','ops','w2',sha256('deny'::bytea));")
    q(reject('PERFORM '+status,'stale policy'))
    q(reject('PERFORM '+status.replace('status(1','status(2'),'denied'))
    check(q("SELECT path_ok('r'),path_ok('r2'),path_ok('rs'),path_ok('rm'),path_ok('ro');"),['f|t|t|t|t'])
    print('revoke one rev only: stale/denied; same occurrence v2, sibling, new parent, other source still locally open')
if __name__=='__main__':
    wire()
    with cluster() as (a,b,_,obs):main(a,b,obs)
