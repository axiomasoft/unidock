-- Дополнительные переходы. По одному вызову в транзакции с SET LOCAL search_path=fs,pg_catalog.
BEGIN;
SET LOCAL search_path=fs,pg_catalog;
CREATE FUNCTION promote(e bigint,r ident,s ident,previous ident) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
 PERFORM FROM gate WHERE ready AND epoch=e FOR UPDATE;
 PERFORM demand(FOUND AND path_ok(r) AND EXISTS(SELECT FROM snapshot WHERE snap=s AND rev=r AND state='sealed'),'denied');
 IF EXISTS(SELECT FROM head WHERE rev=r AND snap=s) THEN RETURN; END IF;
 PERFORM demand((SELECT snap FROM head WHERE rev=r) IS NOT DISTINCT FROM previous,'changed');
 INSERT INTO head VALUES(r,s) ON CONFLICT(rev) DO UPDATE SET snap=excluded.snap;
 UPDATE gate SET catalog_epoch=catalog_epoch+1;
 INSERT INTO event(eid,rev,snap,kind,epoch,proof)
  SELECT uuidv7()::text,r,s,'head.promoted',e,manifest FROM snapshot WHERE snap=s;
END $$;
CREATE FUNCTION tag_set(e bigint,d ident,r ident,ns ident,t ident,a ident,vis text,k ident,on_off boolean)
RETURNS bigint LANGUAGE plpgsql AS $$
DECLARE prior tag;
BEGIN
 PERFORM FROM gate WHERE ready AND epoch=e FOR UPDATE;
 PERFORM demand(FOUND AND (r IS NULL OR path_ok(r)) AND EXISTS(SELECT FROM document WHERE doc=d AND NOT revoked),'denied');
 SELECT * INTO prior FROM tag WHERE command=k;
 IF FOUND THEN
  PERFORM demand((prior.doc,prior.rev,prior.namespace,prior.label,prior.author,prior.visibility,prior.present)
   IS NOT DISTINCT FROM (d,r,ns,t,a,vis,on_off),'tag conflict'); RETURN prior.seq;
 END IF;
 INSERT INTO tag(doc,rev,namespace,label,author,visibility,command,present) VALUES(d,r,ns,t,a,vis,k,on_off)
  RETURNING * INTO prior;
 UPDATE gate SET catalog_epoch=catalog_epoch+1;
 RETURN prior.seq;
END $$;
CREATE FUNCTION open_run(e bigint,id ident,s ident,who ident,profile_id digest,k ident,fp digest,selection jsonb)
RETURNS ident LANGUAGE plpgsql AS $$
DECLARE chosen ident;
BEGIN
 PERFORM guard(e);
 PERFORM FROM snapshot WHERE snap=s FOR UPDATE;
 PERFORM demand(FOUND AND EXISTS(SELECT FROM snapshot WHERE snap=s AND state='sealed' AND path_ok(rev))
  AND EXISTS(SELECT FROM handler WHERE spec=profile_id AND kind='profile' AND status='enabled'),'denied');
 SELECT run INTO chosen FROM run WHERE request_sha=fp AND snap=s AND actor=who AND profile=profile_id AND scope=selection;
 IF NOT FOUND THEN
  INSERT INTO run VALUES(id,s,who,profile_id,fp,NULL,selection,e,'planning'); chosen:=id;
 END IF;
 INSERT INTO request VALUES(who,k,chosen) ON CONFLICT DO NOTHING;
 PERFORM demand(EXISTS(SELECT FROM request WHERE actor=who AND key=k AND run=chosen),'run conflict');
 RETURN chosen;
END $$;
CREATE FUNCTION plan_open() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE r ident;
BEGIN
 IF TG_OP<>'INSERT' THEN RAISE EXCEPTION 'plan fixed'; END IF;
 IF TG_TABLE_NAME='job' THEN
  r:=NEW.run;
  IF r IS NULL THEN
   PERFORM FROM snapshot WHERE snap=NEW.snap AND state='building' FOR SHARE;
   PERFORM demand(FOUND,'snapshot fixed');
   PERFORM FROM part WHERE snap=NEW.snap AND part=NEW.part AND state='pending' FOR UPDATE;
   PERFORM demand(FOUND AND (NEW.stage='read' OR EXISTS(SELECT FROM job WHERE snap=NEW.snap
     AND part=NEW.part AND stage='read' AND state='ready')),'stage plan closed'); RETURN NEW;
  END IF;
 ELSE SELECT run INTO STRICT r FROM job WHERE job=NEW.job;
 END IF;
 PERFORM FROM run WHERE run=r AND state='planning' FOR UPDATE;
 PERFORM demand(FOUND,'plan fixed');
 IF TG_TABLE_NAME='dependency' THEN
  PERFORM demand(EXISTS(SELECT FROM job WHERE job=NEW.prior AND run=r),'foreign dependency');
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER planning BEFORE INSERT ON job FOR EACH ROW EXECUTE FUNCTION plan_open();
CREATE TRIGGER planning BEFORE INSERT OR UPDATE OR DELETE ON input FOR EACH ROW EXECUTE FUNCTION plan_open();
CREATE TRIGGER planning BEFORE INSERT OR UPDATE OR DELETE ON dependency FOR EACH ROW EXECUTE FUNCTION plan_open();
CREATE UNIQUE INDEX one_read ON job(snap,part,stage) WHERE run IS NULL;
CREATE FUNCTION activate(e bigint,r ident,p digest) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
 PERFORM guard(e);
 PERFORM FROM run WHERE run=r AND state='planning' AND epoch=e FOR UPDATE;
 PERFORM demand(FOUND AND EXISTS(SELECT FROM job WHERE run=r)
  AND NOT EXISTS(SELECT FROM job j WHERE j.run=r AND NOT EXISTS
    (SELECT FROM input i WHERE i.job=j.job AND role='target')),'bad plan');
 PERFORM demand(NOT EXISTS(WITH RECURSIVE reach(child,par) AS (
   SELECT d.job,d.prior FROM dependency d JOIN job j USING(job) WHERE j.run=r
   UNION SELECT t.child,d.prior FROM reach t JOIN dependency d ON d.job=t.par)
   SELECT FROM reach WHERE child=par),'cycle');
 PERFORM demand(NOT EXISTS(SELECT FROM input i JOIN job j USING(job)
   WHERE j.run=r AND i.role='target' GROUP BY j.stage,i.snap,i.ref,i.selector
   HAVING count(*)>1),'duplicate target');
 UPDATE run SET state='active',plan_sha=p WHERE run=r;
END $$;
CREATE FUNCTION heartbeat(e bigint,j ident,w ident,f bigint,ttl int) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
 PERFORM guard(e); PERFORM lease(j,w,f,e);
 PERFORM demand(ttl BETWEEN 1 AND 900,'ttl');
 UPDATE job SET expires=clock_timestamp()+make_interval(secs=>ttl) WHERE job=j;
END $$;
-- Перехват возможен только до arm. После arm job уже reconcile.
CREATE FUNCTION reap(j ident,p digest) RETURNS void LANGUAGE plpgsql AS $$
DECLARE a ident;
BEGIN
 PERFORM FROM job WHERE job=j AND state='leased' AND expires<=clock_timestamp() FOR UPDATE;
 IF NOT FOUND THEN RETURN; END IF;
 SELECT id INTO a FROM attempt WHERE job=j AND transport='reserved';
 IF FOUND THEN PERFORM close_bill(a,p,NULL); END IF;
 PERFORM demand(NOT EXISTS(SELECT FROM attempt WHERE job=j AND transport<>'not_sent'),'needs reconcile');
 UPDATE job SET state='ready',worker=NULL,expires=NULL,due=clock_timestamp() WHERE job=j;
END $$;
CREATE FUNCTION cancel_run(e bigint,r ident,who ident,p digest) RETURNS void LANGUAGE plpgsql AS $$
DECLARE a ident;
BEGIN
 PERFORM FROM gate WHERE ready AND epoch=e FOR UPDATE; PERFORM demand(FOUND,'stale policy');
 UPDATE run SET state='cancelled' WHERE run=r AND state IN ('planning','active','paused');
 IF NOT FOUND THEN RETURN; END IF;
 UPDATE job SET state='cancelled',worker=NULL,expires=NULL,fence=fence+1
 WHERE run=r AND state NOT IN ('done','cancelled','failed');
 FOR a IN SELECT id FROM attempt JOIN job USING(job) WHERE run=r AND transport='reserved'
 LOOP PERFORM close_bill(a,p,NULL); END LOOP;
 UPDATE attempt SET funding='frozen' WHERE job IN (SELECT job FROM job WHERE run=r) AND funding='held';
 INSERT INTO audit(actor,action,object_id,decision,epoch,proof) VALUES(who,'cancel_run',r,'cancelled',e,p);
 INSERT INTO event(eid,rev,snap,run,kind,epoch,proof)
  SELECT uuidv7()::text,s.rev,s.snap,r,'run.updated',e,p FROM run u JOIN snapshot s USING(snap) WHERE u.run=r;
END $$;
CREATE FUNCTION allocate(pool_id ident,k ident,op ident,amt bigint) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
 PERFORM FROM resource_pool WHERE pool=pool_id FOR UPDATE;
 IF EXISTS(SELECT FROM allocation WHERE token=k) THEN
  PERFORM demand(EXISTS(SELECT FROM allocation WHERE token=k AND pool=pool_id AND operation=op AND amount=amt
    AND released_by IS NULL),'token conflict'); RETURN;
 END IF;
 UPDATE resource_pool SET allocated=allocated+amt WHERE pool=pool_id AND capacity-allocated>=amt;
 PERFORM demand(FOUND,'quota');
 INSERT INTO allocation VALUES(k,pool_id,op,amt,NULL);
END $$;
CREATE FUNCTION release_resource(k ident,p digest) RETURNS void LANGUAGE plpgsql AS $$
DECLARE a allocation;
BEGIN
 SELECT * INTO STRICT a FROM allocation WHERE token=k;
 PERFORM FROM resource_pool WHERE pool=a.pool FOR UPDATE;
 UPDATE allocation SET released_by=p WHERE token=k AND released_by IS NULL;
 IF FOUND THEN UPDATE resource_pool SET allocated=allocated-a.amount WHERE pool=a.pool; END IF;
END $$;
CREATE FUNCTION switch_index(e bigint,g bigint,p digest) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
 PERFORM FROM gate WHERE ready AND epoch=e FOR UPDATE; PERFORM demand(FOUND,'stale policy');
 UPDATE generation SET state='published',proof=p WHERE gen=g AND state='building'
  AND cut=(SELECT catalog_epoch FROM gate);
 PERFORM demand(FOUND,'stale index');
 UPDATE generation SET state='retired' WHERE gen=(SELECT active_index FROM gate);
 UPDATE gate SET active_index=g;
END $$;
CREATE FUNCTION acknowledge(c ident,id ident,p digest) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
 UPDATE delivery SET ack=p WHERE consumer=c AND eid=id AND ack IS NULL;
 IF NOT FOUND THEN PERFORM demand(EXISTS(SELECT FROM delivery WHERE consumer=c AND eid=id AND ack=p),'ack conflict'); END IF;
END $$;
-- Запрет прямого доступа клиента. Доверенная роль координатора без владения и DDL.
CREATE ROLE fs_coordinator NOLOGIN NOSUPERUSER NOBYPASSRLS;
GRANT USAGE ON SCHEMA fs TO fs_coordinator;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA fs TO fs_coordinator;
GRANT SELECT, INSERT ON ALL TABLES IN SCHEMA fs TO fs_coordinator;
GRANT UPDATE ON gate,document,revision,blob,replica,handler,head,snapshot,part,scan,scan_item,generation,
 migration_item,allocation,resource_pool,wallet,attempt,subscriber,delivery TO fs_coordinator;
GRANT UPDATE(state,epoch,plan_sha) ON run TO fs_coordinator;
GRANT UPDATE(state,worker,expires,epoch,due,fence,reason,stage_result,stage_proof) ON job TO fs_coordinator;
GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA fs TO fs_coordinator;
REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA fs FROM PUBLIC;
COMMIT;
