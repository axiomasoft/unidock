-- Library transactions, immutability triggers, and job leasing.
BEGIN;
SET LOCAL search_path=fs,pg_catalog,pg_temp;
-- Все функции вызываются доверенным координатором, SECURITY INVOKER. Любая ошибка отменяет транзакцию.
DO $$ DECLARE t text; BEGIN
 FOREACH t IN ARRAY ARRAY['lib_block','lib_anchor','lib_link','lib_acquisition','wrk_event','lib_tag','wrk_observation','wrk_ledger',
                          'wrk_outcome','wrk_candidate','wrk_evidence','wrk_verdict','lib_audit'] LOOP
  EXECUTE format('CREATE TRIGGER immutable BEFORE UPDATE OR DELETE ON %I FOR EACH ROW EXECUTE FUNCTION protect()',t);
 END LOOP;
END $$;
CREATE FUNCTION fixed_identity() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 PERFORM demand((to_jsonb(OLD)-TG_ARGV[0])=(to_jsonb(NEW)-TG_ARGV[0]),'identity');
 IF TG_ARGV[0] IN ('revoked','blocked') THEN
  PERFORM demand((to_jsonb(NEW)->>TG_ARGV[0])::boolean,'cannot reopen');
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER identity_guard AFTER UPDATE ON lib_revision FOR EACH ROW EXECUTE FUNCTION fixed_identity('revoked');
CREATE TRIGGER identity_guard BEFORE UPDATE ON lib_document FOR EACH ROW EXECUTE FUNCTION fixed_identity('revoked');
CREATE TRIGGER identity_guard BEFORE UPDATE ON lib_blob FOR EACH ROW EXECUTE FUNCTION fixed_identity('blocked');
CREATE TRIGGER identity_guard BEFORE UPDATE ON lib_replica FOR EACH ROW EXECUTE FUNCTION fixed_identity('state');
CREATE TRIGGER identity_guard BEFORE UPDATE ON lib_handler FOR EACH ROW EXECUTE FUNCTION fixed_identity('status');
CREATE FUNCTION building() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE s ident;
BEGIN
 IF TG_OP='DELETE' THEN RAISE EXCEPTION 'immutable'; END IF;
 IF TG_TABLE_NAME='lib_snapshot' THEN
   IF TG_OP='INSERT' THEN PERFORM demand(NEW.state='building','initial state');
   ELSE
    PERFORM demand(OLD.state='building' AND
     (OLD.snap,OLD.rev,OLD.reader,OLD.build_key)=(NEW.snap,NEW.rev,NEW.reader,NEW.build_key),'sealed');
   END IF;
 ELSE
   SELECT snap INTO s FROM lib_snapshot WHERE snap=NEW.snap AND state='building' FOR SHARE;
   PERFORM demand(FOUND,'sealed');
   IF TG_OP='UPDATE' THEN
    PERFORM demand(OLD.state='pending' AND (OLD.snap,OLD.part,OLD.ordinal,OLD.locator,OLD.acl)=
     (NEW.snap,NEW.part,NEW.ordinal,NEW.locator,NEW.acl),'part fixed');
   ELSIF TG_TABLE_NAME IN ('lib_block','lib_anchor') THEN
    PERFORM demand(EXISTS(SELECT FROM lib_part WHERE snap=s AND part=NEW.part AND state='pending'),'part closed');
   END IF;
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER open BEFORE INSERT OR UPDATE OR DELETE ON lib_snapshot FOR EACH ROW EXECUTE FUNCTION building();
CREATE TRIGGER open BEFORE INSERT OR UPDATE OR DELETE ON lib_part FOR EACH ROW EXECUTE FUNCTION building();
CREATE TRIGGER open BEFORE INSERT ON lib_block FOR EACH ROW EXECUTE FUNCTION building();
CREATE TRIGGER open BEFORE INSERT ON lib_anchor FOR EACH ROW EXECUTE FUNCTION building();
CREATE FUNCTION enqueue() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 INSERT INTO wrk_delivery(consumer,eid) SELECT consumer,NEW.eid FROM wrk_subscriber WHERE active AND NEW.kind=ANY(event_kinds);
 RETURN NEW;
END $$;
CREATE TRIGGER fanout AFTER INSERT ON wrk_event FOR EACH ROW EXECUTE FUNCTION enqueue();
-- Короткий барьер только для регистрации. Затем отдельные порции истории.
CREATE FUNCTION subscribe(e bigint,c ident,v int DEFAULT 1,kinds text[] DEFAULT
 ARRAY['revision.added','revision.revoked','snapshot.sealed','head.promoted','run.updated','quality.changed'])
RETURNS void LANGUAGE plpgsql AS $$
BEGIN
 PERFORM FROM lib_gate WHERE ready AND epoch=e FOR UPDATE;
 PERFORM demand(FOUND,'stale policy');
 INSERT INTO wrk_subscriber(consumer,active,wire_version,event_kinds) VALUES(c,true,v,kinds)
 ON CONFLICT(consumer) DO UPDATE SET active=true
 WHERE wrk_subscriber.wire_version=v AND wrk_subscriber.event_kinds=kinds;
 PERFORM demand(FOUND,'new subscriber required');
END $$;
CREATE FUNCTION resync(e bigint,c ident,cursor_id ident,lim int)
RETURNS SETOF wrk_event LANGUAGE plpgsql AS $$
BEGIN
 PERFORM guard(e); PERFORM demand(lim BETWEEN 1 AND 1000,'limit');
 RETURN QUERY WITH page AS MATERIALIZED (
   SELECT t.* FROM wrk_event t JOIN wrk_subscriber s ON s.consumer=c AND s.active AND t.kind=ANY(s.event_kinds)
   WHERE cursor_id IS NULL OR t.eid>cursor_id ORDER BY t.eid LIMIT lim
 ), backlog AS (INSERT INTO wrk_delivery(consumer,eid) SELECT c,eid FROM page ON CONFLICT DO NOTHING)
 SELECT * FROM page ORDER BY eid;
END $$;
-- G1. Внешняя запись и read-back уже завершены. fingerprint включает источник, ACL, версию, родителя и SHA.
CREATE FUNCTION receive(e bigint, origin ident,k ident,fp digest,r ident,d ident,v bigint,
 parent_id ident,idx int,rule ident,h digest,sz bigint,st ident,obj ident,ov ident,
 until_ts timestamptz,proof jsonb,raw_name bytea DEFAULT NULL,mode text DEFAULT 'managed')
 RETURNS ident LANGUAGE plpgsql AS $$
DECLARE a lib_acquisition; dep smallint:=0; old lib_revision;
BEGIN
 PERFORM FROM lib_gate WHERE ready AND epoch=e FOR UPDATE;
 PERFORM demand(FOUND,'stale policy');
 SELECT * INTO a FROM lib_acquisition WHERE source=origin AND delivery_key=k;
 IF FOUND THEN
   PERFORM demand(path_ok(a.rev),'denied');
   PERFORM demand(a.request_sha=fp AND
    EXISTS(SELECT FROM lib_revision WHERE rev=a.rev AND sha=h),'request conflict');
   RETURN a.rev;
 END IF;
 IF parent_id IS NOT NULL THEN
   PERFORM demand(path_ok(parent_id),'parent closed');
   SELECT depth+1 INTO dep FROM lib_revision WHERE rev=parent_id;
 END IF;
 PERFORM demand(until_ts>clock_timestamp(),'retention');
 INSERT INTO lib_blob(sha,bytes) VALUES(h,sz) ON CONFLICT DO NOTHING;
 PERFORM demand(EXISTS(SELECT FROM lib_blob WHERE sha=h AND bytes=sz AND NOT blocked),'bytes conflict');
 INSERT INTO lib_replica VALUES(st,obj,ov,h,mode,clock_timestamp(),until_ts,'held') ON CONFLICT DO NOTHING;
 PERFORM demand(EXISTS(SELECT FROM lib_replica WHERE (store,object_id,ver)=(st,obj,ov) AND sha=h AND
                       state='held' AND retain_to>=until_ts),'replica conflict');
 INSERT INTO lib_document(doc) VALUES(d) ON CONFLICT DO NOTHING;
 SELECT * INTO old FROM lib_revision WHERE doc=d AND version_no=v;
 IF FOUND THEN
  PERFORM demand((old.sha,old.parent,old.entry_no,old.acl,old.name_bytes) IS NOT DISTINCT FROM
   (h,parent_id,idx,rule,raw_name),'revision conflict');
  r:=old.rev;
 ELSE
  INSERT INTO lib_revision(rev,doc,version_no,parent,entry_no,depth,acl,sha,name_bytes,availability,retain_to)
   VALUES(r,d,v,parent_id,idx,dep,rule,h,raw_name,'held',until_ts);
  UPDATE lib_gate SET catalog_epoch=catalog_epoch+1;
  INSERT INTO wrk_event(eid,rev,kind,epoch,proof) VALUES(uuidv7()::text,r,'revision.added',e,fp);
 END IF;
 PERFORM demand(path_ok(r),'denied');
 INSERT INTO lib_acquisition(source,delivery_key,request_sha,rev,retain_to,source_proof) VALUES(origin,k,fp,r,until_ts,proof);
 RETURN r;
END $$;
CREATE FUNCTION revoke_path(e bigint,r ident,actor_id ident,w ident,p digest) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
 PERFORM FROM lib_gate WHERE epoch=e FOR UPDATE;
 PERFORM demand(FOUND,'stale policy');
 UPDATE lib_revision SET revoked=true WHERE rev=r AND NOT revoked;
 IF NOT FOUND THEN PERFORM demand(EXISTS(SELECT FROM lib_revision WHERE rev=r),'missing'); RETURN; END IF;
 UPDATE lib_gate SET epoch=e+1,watermark=w,catalog_epoch=catalog_epoch+1;
 INSERT INTO lib_audit(actor,action,object_id,decision,epoch,proof) VALUES(actor_id,'revoke',r,'closed',e+1,p);
 INSERT INTO wrk_event(eid,rev,kind,epoch,proof) VALUES(uuidv7()::text,r,'revision.revoked',e+1,p);
END $$;
-- Job lease. Стандартные операции: READ COMMITTED, порядок gate -> snapshot -> job -> attempt -> wallet.
CREATE FUNCTION claim(e bigint,w ident,ttl integer) RETURNS SETOF wrk_job LANGUAGE plpgsql AS $$
BEGIN
 PERFORM guard(e); PERFORM demand(ttl BETWEEN 1 AND 900,'ttl');
 RETURN QUERY WITH pick AS (
 SELECT j.job FROM wrk_job j JOIN lib_snapshot s USING(snap) LEFT JOIN wrk_run u ON u.run=j.run
 WHERE j.epoch=e AND j.state='ready' AND j.due<=clock_timestamp() AND path_ok(s.rev)
   AND (j.stage<>'ocr' OR EXISTS(SELECT FROM wrk_job b WHERE (b.snap,b.part,b.stage,b.state)=(j.snap,j.part,'read','done')))
   AND ((j.run IS NULL AND s.state='building' AND EXISTS(
    SELECT FROM lib_handler WHERE spec=s.reader AND kind='reader' AND status='enabled'))
    OR (s.state='sealed' AND u.state='active' AND u.epoch=e AND EXISTS(
    SELECT FROM lib_handler WHERE spec=u.profile AND kind='profile' AND status='enabled')))
   AND NOT EXISTS(SELECT FROM wrk_dependency d JOIN wrk_job p ON p.job=d.prior WHERE d.job=j.job AND p.state<>'done')
 ORDER BY j.due,j.job LIMIT 1 FOR UPDATE OF j SKIP LOCKED)
 UPDATE wrk_job j SET state='leased',worker=w,fence=j.fence+1,expires=clock_timestamp()+make_interval(secs=>ttl)
 FROM pick WHERE j.job=pick.job RETURNING j.*;
END $$;
CREATE FUNCTION lease(j ident,w ident,f bigint,e bigint) RETURNS wrk_job LANGUAGE plpgsql AS $$
DECLARE x wrk_job;
BEGIN
 SELECT * INTO x FROM wrk_job WHERE job=j FOR UPDATE;
 PERFORM demand(x.epoch=e AND x.worker=w AND x.fence=f AND x.state='leased'
   AND x.expires>clock_timestamp(),'lease lost');
 RETURN x;
END $$;
-- Один блок и все входы в него. Внешняя проверка декодером обязательна до передачи raw_sha.
CREATE FUNCTION put(e bigint,j ident,w ident,f bigint,i integer,c text,sz integer,h digest,b bytea,
 span jsonb,refs jsonb) RETURNS ident LANGUAGE plpgsql AS $$
DECLARE x wrk_job; s lib_snapshot; prior lib_block; event_id ident; ref_map jsonb;
BEGIN
 PERFORM guard(e);
 SELECT t.* INTO s FROM lib_snapshot t JOIN wrk_job q USING(snap) WHERE q.job=j FOR SHARE OF t;
 PERFORM demand(path_ok(s.rev) AND s.state='building','snapshot closed');
 x:=lease(j,w,f,e);
 PERFORM demand(x.run IS NULL AND refs<>'{}' AND jsonb_typeof(refs)='object','invalid packet');
 PERFORM demand(EXISTS(SELECT FROM lib_part WHERE snap=x.snap AND part=x.part AND state='pending'),'closed');
 SELECT * INTO prior FROM lib_block WHERE (snap,part,n)=(s.snap,x.part,i);
 IF FOUND THEN
  SELECT jsonb_object_agg(ref,locator) INTO ref_map FROM lib_anchor WHERE (snap,part,n)=(s.snap,x.part,i);
  SELECT eid INTO event_id FROM wrk_event WHERE (snap,part,n)=(s.snap,x.part,i) AND proof=h;
  PERFORM demand((prior.input_sha,prior.raw_sha,prior.raw_size,prior.bounds,ref_map)=(x.work_sha,h,sz,span,refs)
    AND sha256(prior.body)=prior.packed_sha AND event_id IS NOT NULL,'block conflict');
  RETURN event_id;
 END IF;
 INSERT INTO lib_block VALUES(s.snap,x.part,i,c,sz,h,sha256(b),b,span,x.work_sha);
 INSERT INTO lib_anchor SELECT s.snap,key,x.part,i,value FROM jsonb_each(refs);
 INSERT INTO wrk_event(eid,rev,snap,part,n,kind,epoch,proof)
  VALUES(uuidv7()::text,s.rev,s.snap,x.part,i,'block.stored',e,h) RETURNING eid INTO event_id;
 RETURN event_id;
END $$;
CREATE FUNCTION finish_part(e bigint,j ident,w ident,f bigint,total int,status text,why ident,p digest)
 RETURNS void LANGUAGE plpgsql AS $$
DECLARE x wrk_job; s lib_snapshot;
BEGIN
 PERFORM guard(e);
 SELECT t.* INTO s FROM lib_snapshot t JOIN wrk_job q USING(snap) WHERE q.job=j FOR SHARE OF t;
 x:=lease(j,w,f,e);
 PERFORM demand(x.run IS NULL AND path_ok(s.rev) AND s.state='building' AND
  status IN ('stored','empty','gap') AND (status='stored' OR why IS NOT NULL),'part denied');
 PERFORM FROM lib_part WHERE snap=x.snap AND part=x.part AND state='pending' FOR UPDATE;
 PERFORM demand(FOUND,'part closed');
 -- total накопительный, нумерация n сплошная на part. Слои различаются по work_sha.
 PERFORM demand((SELECT count(*)=total AND coalesce(max(n),-1)=total-1 AND
   (status='gap' OR (count(*) FILTER(WHERE input_sha=x.work_sha)>0)=(status='stored'))
   FROM lib_block WHERE snap=x.snap AND part=x.part),'incomplete blocks');
 UPDATE wrk_job SET state='done',worker=NULL,expires=NULL,stage_result=status,stage_proof=p,reason=why WHERE job=j;
 IF EXISTS(SELECT FROM wrk_job WHERE snap=x.snap AND part=x.part AND run IS NULL AND state<>'done') THEN RETURN; END IF;
 UPDATE lib_part SET state=CASE WHEN z.gap THEN 'gap' WHEN total=0 THEN 'empty' ELSE 'stored' END,
  reason=CASE WHEN z.gap THEN z.gap_reason WHEN total=0 THEN why END,proof=z.manifest,blocks=total
 FROM (SELECT bool_or(stage_result='gap') gap,min(reason) FILTER(WHERE stage_result='gap') gap_reason,
   sha256(string_agg(stage_proof::bytea,''::bytea ORDER BY stage COLLATE "C")) manifest
   FROM wrk_job WHERE snap=x.snap AND part=x.part AND run IS NULL) z
 WHERE snap=x.snap AND part=x.part;
END $$;
CREATE FUNCTION seal(e bigint,s ident,h digest,inv digest,total bigint,why ident DEFAULT NULL) RETURNS void LANGUAGE plpgsql AS $$
DECLARE t lib_snapshot;
BEGIN
 PERFORM guard(e);
 SELECT * INTO t FROM lib_snapshot WHERE snap=s FOR UPDATE;
 PERFORM demand(path_ok(t.rev) AND t.state='building' AND
  (SELECT count(*)=total AND coalesce(max(ordinal),-1)=total-1 AND bool_or(state='pending') IS NOT TRUE FROM lib_part WHERE snap=s)
  AND NOT EXISTS(SELECT FROM wrk_job WHERE snap=s AND run IS NULL AND state<>'done'),'incomplete inventory');
 PERFORM demand(NOT EXISTS(
   SELECT FROM lib_part p LEFT JOIN LATERAL
   (SELECT count(*) AS cnt,max(n) AS last_n FROM lib_block b WHERE b.snap=p.snap AND b.part=p.part) z ON true
    WHERE p.snap=s AND (p.blocks<>z.cnt OR coalesce(z.last_n,-1)<>p.blocks-1))
  AND NOT EXISTS(SELECT FROM lib_block b WHERE b.snap=s AND
    (NOT EXISTS(SELECT FROM lib_anchor a WHERE (a.snap,a.part,a.n)=(b.snap,b.part,b.n))
    OR NOT EXISTS(SELECT FROM wrk_event ev WHERE (ev.snap,ev.part,ev.n)=(b.snap,b.part,b.n)
        AND ev.kind='block.stored' AND ev.proof=b.raw_sha))),'unwitnessed block');
 UPDATE lib_snapshot SET state='sealed',inventory=CASE WHEN why IS NULL THEN 'complete' ELSE 'partial' END,
   expected=CASE WHEN why IS NULL THEN total END,manifest=h,inventory_proof=inv,reason=why WHERE snap=s;
 INSERT INTO wrk_event(eid,rev,snap,kind,epoch,proof) VALUES(uuidv7()::text,t.rev,s,'snapshot.sealed',e,h);
END $$;
COMMIT;
