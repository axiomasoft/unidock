"""One disposable cluster, two databases. No DSN, no credentials, no external effects."""
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'p03'))
from db import cluster, reject as negative, check, ROOT

def reject(sql, reason):
    return negative(sql.rstrip(';'),reason)

with cluster() as (a,b,client,_):
    q=a.query
    print(q("SHOW server_version; SHOW transaction_isolation;"))
    for n in (1,2,3,4,5,6,8,10,9,7):
        path=next((ROOT/'sql').glob(f'p*/{n:02}-*sql'))
        (client.query if n==5 else q)('SET search_path=fs,pg_catalog;\n'+path.read_text())
    check(q("SELECT count(*) FROM pg_tables WHERE schemaname='fs';"),['48'])
    print("fs tables 48, prepared",*q('SELECT count(*) FROM pg_prepared_statements;'))
    q("""CREATE FUNCTION h(text) RETURNS bytea LANGUAGE sql AS 'SELECT sha256(convert_to($1,''UTF8''))';
    GRANT EXECUTE ON FUNCTION h TO fs_ingress,fs_coordinator;
    INSERT INTO policy_version VALUES(h('pol'),h('c'),NULL,'{"minimum_recovery":"recheck_layer"}','lab');
    INSERT INTO gate(space,epoch,ready,watermark,policy_sha) VALUES(uuidv7(),1,true,'w1',h('pol'));
    SELECT subscribe(1,'x'); SELECT subscribe(1,'old',1,ARRAY['revision.revoked','head.promoted']);
    INSERT INTO handler VALUES(h('r'),'xml','1','reader','{}','enabled'),
     (h('p'),'p','1','profile','{}','enabled'),(h('c'),'c','1','executor','{}','enabled');
    INSERT INTO wallet VALUES('w','launch',10,10);
    SET ROLE fs_ingress;""")
    origin='[{"kind":"document","id":"17","version":"51","ordinal":3,"inventory":"L"}]'
    def delivery(key,days=1,chain=origin,v=1):
        return f"""SELECT rev FROM receive_bound(1,'peer','{key}',h('{key}'),'document','0042','A','v{v}',{v},
         '{chain}','acl',h('raw'),3,'disk','{key}','1',now()+interval '{days} day');"""
    q(reject("SELECT * FROM revision","permission denied"))
    check(q("SELECT has_function_privilege('fs.receive','EXECUTE');".replace("'fs.receive'", "(SELECT oid FROM pg_proc WHERE proname='receive' AND pronamespace='fs'::regnamespace)")),['f'])
    q('BEGIN;')
    r=q(delivery('k'))[0]
    b.query('SET search_path=fs,pg_catalog; SET ROLE fs_ingress; SET lock_timeout=150;')
    b.query(reject(delivery('k'),"lock timeout"))
    q("COMMIT;")
    check(b.query(delivery('k')),[r])
    q(reject(delivery('b',chain=origin.replace('51','52')),'version conflict'))
    check(q(delivery('b',2)),[r])
    check(q("SELECT rev,replica_alive FROM host_status(1,'peer','k',h('k'));"),[r+'|t'])
    q("RESET ROLE;")
    check(q("SELECT count(*),count(distinct rev),max(retain_to)>now()+interval '36 hours' FROM acquisition;"),['2|1|t'])
    check(q("SELECT count(*) FROM event;"),['1'])
    print('G1 restricted, contention, lost ACK, immutable origin, two retention floors OK')
    q("SET ROLE fs_coordinator;")
    def start(s,rev=r):
        q(f"""EXECUTE start_snapshot('{s}','{rev}',h('r'),h('{s}'));
        EXECUTE plan_part('{s}','p317',0,'{{"kind":"page"}}','a');
        EXECUTE schedule('read{s}','{s}','p317',NULL,'read',h('read{s}'),1);
        EXECUTE schedule('ocr{s}','{s}','p317',NULL,'ocr',h('ocr{s}'),1);""")
    def finish(s,raster=True):
        for i,stage in enumerate(('read','ocr')):
            j=stage+s
            check(q("SELECT job FROM claim(1,'w',60);"),[j])
            put=f"""SELECT put(1,'{j}','w',1,{i},'{'png1' if raster and not i else 'json1'}',1,h('x'),'x','{{}}','{{"{stage}":{{}}}}');"""
            check(q(put),q(put))
            q(f"SELECT finish_part(1,'{j}','w',1,{i+1},'stored',NULL,h('proof'));")
        q(f"SELECT seal(1,'{s}',h('manifest'),h('inv'),1);")
    start('s')
    finish('s')
    q(f"""SELECT promote(1,'{r}','s',NULL);
    EXECUTE add_index(h('r'));
    EXECUTE stage_entry(1,'s','ocr',0,'600','{{}}');
    SELECT switch_index(1,1,h('index'));""")
    q("SET ROLE fs_ingress;")
    r2=q(delivery('later',v=2))[0]
    q("SET ROLE fs_coordinator;")
    hits=f"EXECUTE hits(1,'600',NULL,NULL,NULL,5,ARRAY['{r}','{r2}']::ident[],ARRAY['s']::ident[]);"
    check(q(hits),['s|ocr|0|t'])
    q(f"SELECT start_scan(1,'scan','u',h('q'),'q','{{}}',ARRAY['{r}']::ident[]);")
    check(len(q(f"EXECUTE scan_next(1,'scan','u',10,ARRAY['{r}']::ident[]);")),2)
    q(reject("SELECT * FROM scan_next(2,'scan','u',10,ARRAY[]::ident[])",'stale policy'))
    check(q("SELECT count(*) FROM delivery JOIN event USING(eid) WHERE kind='block.stored';"),['0'])
    print('G2-G3 read+ocr, block replay, seal expected=1, G10 latest gap, scan guard, event mask OK')
    q("""SELECT open_run(1,'u1','s','a',h('p'),'k',h('run'),'{}');
    EXECUTE schedule('job','s','p317','u1','analyze',h('job'),1);
    EXECUTE plan_input('job','t','s','ocr','{}','target',h('t'));
    SELECT activate(1,'u1',h('plan')); SELECT job FROM claim(1,'w',60);
    SELECT reserve(1,'job','w',1,'a',h('c'),'con','k',h('b'),'m','w',1,now()+interval '1 hour');""")
    q(reject("SELECT arm(1,'job','w',1,'a')","host grant"))
    def token(op):
        return f"""jsonb_build_object('attempt','a','bundle',encode(h('b'),'hex'),'action','{op}','epoch',1,
          'watermark','w1','signature','stub','proof',encode(h('{op}'),'hex'),'expires_at',now()+interval '4 seconds')"""
    stale=token('arm').replace("now()+","now()-")
    q(reject(f"SELECT arm(1,'job','w',1,'a',{stale})","host grant"))
    q(reject(f"SELECT arm(1,'job','w',1,'a',{token('call.armed')})","host grant"))
    q(f"SELECT arm(1,'job','w',1,'a',{token('arm')});")
    q(reject("SELECT step_record(1,'a',h('call'),'call.armed','{}')",'host grant'))
    check(q(f"""SELECT step_record(1,'a',h('call'),'call.armed',
     jsonb_build_object('grant_sha',t->>'proof'),t) FROM (SELECT {token('call.armed')} t) z;"""),['t'])
    q(reject("SELECT observe('a',h('missing'),'received','{}')",'receipt mismatch'))
    q("""SELECT observe('a',h('obs'),'unknown','{}');
    SELECT abandon_attempt(1,'a','expired',h('lost')); SELECT abandon_attempt(1,'a','expired',h('lost'));""")
    check(q("SELECT transport,funding,state FROM attempt JOIN job USING(job);"),['terminal|frozen|failed'])
    q("""SELECT close_bill('a',h('bill'),1); SELECT adjust(1,'a',1,h('refund')); SELECT adjust(1,'a',1,h('refund'));
    SELECT cancel_run(1,'u1','u',h('stop'));""")
    check(q("EXECUTE settle_check;"),[])
    check(q("SELECT remaining FROM wallet;"),['10'])
    print('G4-G9 missing, expired and wrong-action grants denied, received without digest denied, stub token, unknown→terminal frozen, settle+adjust replay, cancel OK')
    start('s2')
    q("""SELECT report_issue(1,'i','u','k','s','ocr','ocr',h('i'));
    SELECT report_issue(1,'j','u','k2','s','unmapped','analysis',h('j'));""")
    check(q(hits),[])
    check(q(f"EXECUTE get_block('s','{r}','p317','ocr');"),[])
    q(reject(f"SELECT * FROM scan_next(1,'scan','u',10,ARRAY['{r}']::ident[])",'scan paused'))
    finish('s2')
    q("""SELECT resolve_layers(1,'s',ARRAY['i','j']::ident[],'s2',h('fix'));
    SELECT report_issue(1,'late','u','k3','s','ocr','ocr',h('late'));
    SELECT resolve_issue(1,'late','fixed','s2',h('latefix'));""")
    check(q("SELECT snap FROM head;"),['s2'])
    check(q("SELECT count(*) FROM delivery JOIN event USING(eid) WHERE consumer='old' AND kind='quality.changed';"),['0'])
    q("SELECT acknowledge('x',eid,h('ack')) FROM delivery WHERE consumer='x';")
    check(q("SELECT count(*) FROM resync(1,'x',NULL,100) WHERE kind='head.promoted';"),['2'])
    app=client.query
    app('SET search_path=sink,pg_catalog;')
    for g in (1,2,1):
        app(f"SELECT apply('00000000-0000-0000-0000-000000000001','x','e{g}',sha256('e{g}'),'applied','key','s{g}',{g});")
    check(app('SELECT result_ref FROM latest_effect;'),['s2'])
    print('G11 versioned effect, resync after ACK, v1 shadow, G14-G17 whole_snapshot, joint + historical fix OK')
    q("""RESET ROLE; INSERT INTO replica VALUES('disk','o','1',h('raw'),'managed',now(),now(),'held');
      SET ROLE fs_coordinator;""")
    # Bootstrap an expired, otherwise releasable scan. No wait or mutable clocks.
    q("""RESET ROLE;
    INSERT INTO blob VALUES(h('page'),1);
    INSERT INTO replica VALUES('disk','scan','1',h('page'),'managed',now()-interval '2 days',now()-interval '1 day','held');
    INSERT INTO document VALUES('scan');
    INSERT INTO revision(rev,doc,version_no,depth,acl,sha,availability,retain_to)
      VALUES('scan','scan',1,0,'a',h('page'),'held',now()-interval '1 day');
    INSERT INTO acquisition(source,delivery_key,request_sha,rev,retain_to,source_proof)
      VALUES('lab','scan',h('scan'),'scan',now()-interval '1 day','{}');
    SET ROLE fs_coordinator;""")
    for snap,raster,prior in [('flat',False,'NULL'),('image',True,"'flat'")]:
        start(snap,'scan')
        finish(snap,raster)
        q(f"""SELECT promote(1,'scan','{snap}',{prior});
        INSERT INTO release_vote VALUES('lab','scan',h('pol'),1,'{snap}',now()-interval '1 hour',now()+interval '1 hour',h('{snap}'),NULL);""")
        retire="SELECT arm_retirement(1,h('pol'),'scan','disk','scan','1',h('d'),'recheck_layer');"
        if raster:
            check(q(retire),['t'])
            check(q(retire),['f'])
        else:q(reject(retire,'recovery floor'))
    print('D13 scan with all votes, no png1 denied, png1 marker allows one ticket only')
    start('s3')
    q(reject("SELECT arm_retirement(1,h('pol'),'t','disk','o','1',h('d'))",'active work'))
    q("""RESET ROLE; INSERT INTO blob VALUES(h('orphan'),5);
      INSERT INTO replica VALUES('disk','z','1',h('orphan'),'managed',now(),now(),'held');
      INSERT INTO audit(actor,action,object_id,decision,epoch,proof) VALUES('u','orphan_verified','z','detached',1,h('d'));
      SELECT arm_retirement(1,h('pol'),'z','disk','z','1',h('d'),'orphan');""")
    for state in ('retiring','removed'):
        q(reject(f"UPDATE replica SET state='held' WHERE object_id='z' AND state='{state}'",'replica transition'))
        if state=='retiring':q("SELECT finish_retirement('z',h('done'));")
    q("UPDATE replica SET state='lost' WHERE sha=h('raw');")
    check(q("SELECT replica_alive FROM host_status(1,'peer','k',h('k'));"),['f'])
    q(f"SELECT revoke_path(1,'{r}','u','w2',h('deny'));")
    q(reject(delivery('k').replace('bound(1','bound(2'),'denied'))
    q("""INSERT INTO bench.study VALUES(h('study'),ARRAY[h('src')]::digest[],ARRAY[h('route')]::digest[],1,h('pr'),'test');""")
    trial="INSERT INTO bench.result VALUES(h('study'),h('src'),h('route'),1,'ok','u1',h('t'),h('ans'),NULL);"
    q(reject(trial,'check constraint'))
    q(trial.replace('NULL',"h('identity')"))
    q("INSERT INTO bench.score VALUES(h('study'),h('src'),h('route'),1,h('sc'),h('g'),'loss',h('det'));")
    q(reject("UPDATE bench.score SET verdict='exact'","immutable benchmark"))
    print('D13 building veto, orphan ticket, no resurrection, replica_alive=false, revoked replay denied, D15 negative checks OK')
