-- Operational transitions and explicit least-privilege RBAC grants.
BEGIN;
SET LOCAL search_path=fs,pg_catalog,pg_temp;
CREATE FUNCTION promote(e bigint,r ident,s ident,previous ident) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
 PERFORM FROM lib_gate WHERE ready AND epoch=e FOR UPDATE;
 PERFORM demand(FOUND AND path_ok(r) AND EXISTS(SELECT FROM lib_snapshot WHERE snap=s AND rev=r AND state='sealed'),'denied');
 IF EXISTS(SELECT FROM lib_head WHERE rev=r AND snap=s) THEN RETURN; END IF;
 PERFORM demand((SELECT snap FROM lib_head WHERE rev=r) IS NOT DISTINCT FROM previous,'changed');
 INSERT INTO lib_head VALUES(r,s) ON CONFLICT(rev) DO UPDATE SET snap=excluded.snap;
 UPDATE lib_gate SET catalog_epoch=catalog_epoch+1;
 INSERT INTO wrk_event(eid,rev,snap,kind,epoch,proof,head_generation)
  SELECT uuidv7()::text,r,s,'head.promoted',e,manifest,(SELECT catalog_epoch FROM lib_gate) FROM lib_snapshot WHERE snap=s;
END $$;
CREATE FUNCTION tag_set(e bigint,d ident,r ident,ns ident,t ident,a ident,vis text,k ident,on_off boolean)
RETURNS bigint LANGUAGE plpgsql AS $$
DECLARE prior lib_tag;
BEGIN
 PERFORM FROM lib_gate WHERE ready AND epoch=e FOR UPDATE;
 PERFORM demand(FOUND AND (r IS NULL OR path_ok(r)) AND EXISTS(SELECT FROM lib_document WHERE doc=d AND NOT revoked),'denied');
 SELECT * INTO prior FROM lib_tag WHERE command=k;
 IF FOUND THEN
  PERFORM demand((prior.doc,prior.rev,prior.namespace,prior.label,prior.author,prior.visibility,prior.present)
   IS NOT DISTINCT FROM (d,r,ns,t,a,vis,on_off),'tag conflict'); RETURN prior.seq;
 END IF;
 INSERT INTO lib_tag(doc,rev,namespace,label,author,visibility,command,present) VALUES(d,r,ns,t,a,vis,k,on_off)
  RETURNING * INTO prior;
 UPDATE lib_gate SET catalog_epoch=catalog_epoch+1;
 RETURN prior.seq;
END $$;
CREATE FUNCTION open_run(e bigint,id ident,s ident,who ident,profile_id digest,k ident,fp digest,selection jsonb)
RETURNS ident LANGUAGE plpgsql AS $$
DECLARE chosen ident;
BEGIN
 PERFORM guard(e);
 PERFORM FROM lib_snapshot WHERE snap=s FOR UPDATE;
 PERFORM demand(FOUND AND EXISTS(SELECT FROM lib_snapshot WHERE snap=s AND state='sealed' AND path_ok(rev))
  AND EXISTS(SELECT FROM lib_handler WHERE spec=profile_id AND kind='profile' AND status='enabled'),'denied');
 SELECT run INTO chosen FROM wrk_run WHERE request_sha=fp AND snap=s AND actor=who AND profile=profile_id AND scope=selection;
 IF NOT FOUND THEN
  INSERT INTO wrk_run VALUES(id,s,who,profile_id,fp,NULL,selection,e,'planning'); chosen:=id;
 END IF;
 INSERT INTO wrk_request VALUES(who,k,chosen) ON CONFLICT DO NOTHING;
 PERFORM demand(EXISTS(SELECT FROM wrk_request WHERE actor=who AND key=k AND run=chosen),'run conflict');
 RETURN chosen;
END $$;
CREATE FUNCTION plan_open() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE r ident;
BEGIN
 IF TG_OP<>'INSERT' THEN RAISE EXCEPTION 'plan fixed'; END IF;
 IF TG_TABLE_NAME='wrk_job' THEN
  r:=NEW.run;
  IF r IS NULL THEN
   PERFORM FROM lib_snapshot WHERE snap=NEW.snap AND state='building' FOR SHARE;
   PERFORM demand(FOUND,'snapshot fixed');
   PERFORM FROM lib_part WHERE snap=NEW.snap AND part=NEW.part AND state='pending' FOR UPDATE;
   PERFORM demand(FOUND AND (NEW.stage='read' OR EXISTS(SELECT FROM wrk_job WHERE snap=NEW.snap
     AND part=NEW.part AND stage='read' AND state='ready')),'stage plan closed'); RETURN NEW;
  END IF;
 ELSE SELECT run INTO STRICT r FROM wrk_job WHERE job=NEW.job;
 END IF;
 PERFORM FROM wrk_run WHERE run=r AND state='planning' FOR UPDATE;
 PERFORM demand(FOUND,'plan fixed');
 IF TG_TABLE_NAME='wrk_dependency' THEN
  PERFORM demand(EXISTS(SELECT FROM wrk_job WHERE job=NEW.prior AND run=r),'foreign dependency');
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER planning BEFORE INSERT ON wrk_job FOR EACH ROW EXECUTE FUNCTION plan_open();
CREATE TRIGGER planning BEFORE INSERT OR UPDATE OR DELETE ON wrk_input FOR EACH ROW EXECUTE FUNCTION plan_open();
CREATE TRIGGER planning BEFORE INSERT OR UPDATE OR DELETE ON wrk_dependency FOR EACH ROW EXECUTE FUNCTION plan_open();
CREATE FUNCTION activate(e bigint,r ident,p digest) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
 PERFORM guard(e);
 PERFORM FROM wrk_run WHERE run=r AND state='planning' AND epoch=e FOR UPDATE;
 PERFORM demand(FOUND AND EXISTS(SELECT FROM wrk_job WHERE run=r)
  AND NOT EXISTS(SELECT FROM wrk_job j WHERE j.run=r AND NOT EXISTS
    (SELECT FROM wrk_input i WHERE i.job=j.job AND role='target')),'bad plan');
 PERFORM demand(NOT EXISTS(WITH RECURSIVE reach(child,par) AS (
   SELECT d.job,d.prior FROM wrk_dependency d JOIN wrk_job j USING(job) WHERE j.run=r
   UNION SELECT t.child,d.prior FROM reach t JOIN wrk_dependency d ON d.job=t.par)
   SELECT FROM reach WHERE child=par),'cycle');
 PERFORM demand(NOT EXISTS(SELECT FROM wrk_input i JOIN wrk_job j USING(job)
   WHERE j.run=r AND i.role='target' GROUP BY j.stage,i.snap,i.ref,i.selector
   HAVING count(*)>1),'duplicate target');
 UPDATE wrk_run SET state='active',plan_sha=p WHERE run=r;
END $$;
CREATE FUNCTION heartbeat(e bigint,j ident,w ident,f bigint,ttl int) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
 PERFORM guard(e); PERFORM lease(j,w,f,e);
 PERFORM demand(ttl BETWEEN 1 AND 900,'ttl');
 UPDATE wrk_job SET expires=clock_timestamp()+make_interval(secs=>ttl) WHERE job=j;
END $$;
-- Перехват возможен только до arm. После arm job уже reconcile.
CREATE FUNCTION reap(j ident,p digest) RETURNS void LANGUAGE plpgsql AS $$
DECLARE a ident;
BEGIN
 PERFORM FROM wrk_job WHERE job=j AND state='leased' AND expires<=clock_timestamp() FOR UPDATE;
 IF NOT FOUND THEN RETURN; END IF;
 SELECT id INTO a FROM wrk_attempt WHERE job=j AND transport='reserved';
 IF FOUND THEN PERFORM close_bill(a,p,NULL); END IF;
 PERFORM demand(NOT EXISTS(SELECT FROM wrk_attempt WHERE job=j AND transport<>'not_sent'),'needs reconcile');
 UPDATE wrk_job SET state='ready',worker=NULL,expires=NULL,due=clock_timestamp() WHERE job=j;
END $$;
CREATE FUNCTION cancel_run(e bigint,r ident,who ident,p digest) RETURNS void LANGUAGE plpgsql AS $$
DECLARE a ident;
BEGIN
 PERFORM FROM lib_gate WHERE ready AND epoch=e FOR UPDATE; PERFORM demand(FOUND,'stale policy');
 UPDATE wrk_run SET state='cancelled' WHERE run=r AND state IN ('planning','active','paused');
 IF NOT FOUND THEN RETURN; END IF;
 UPDATE wrk_job SET state='cancelled',worker=NULL,expires=NULL,fence=fence+1
 WHERE run=r AND state NOT IN ('done','cancelled','failed');
 FOR a IN SELECT id FROM wrk_attempt JOIN wrk_job USING(job) WHERE run=r AND transport='reserved'
 LOOP PERFORM close_bill(a,p,NULL); END LOOP;
 UPDATE wrk_attempt SET funding='frozen' WHERE job IN (SELECT job FROM wrk_job WHERE run=r) AND funding='held';
 INSERT INTO lib_audit(actor,action,object_id,decision,epoch,proof) VALUES(who,'cancel_run',r,'cancelled',e,p);
 INSERT INTO wrk_event(eid,rev,snap,run,kind,epoch,proof)
  SELECT uuidv7()::text,s.rev,s.snap,r,'run.updated',e,p FROM wrk_run u JOIN lib_snapshot s USING(snap) WHERE u.run=r;
END $$;
CREATE FUNCTION allocate(pool_id ident,k ident,op ident,amt bigint) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
 PERFORM FROM lib_resource_pool WHERE pool=pool_id FOR UPDATE;
 IF EXISTS(SELECT FROM lib_allocation WHERE token=k) THEN
  PERFORM demand(EXISTS(SELECT FROM lib_allocation WHERE token=k AND pool=pool_id AND operation=op AND amount=amt
    AND released_by IS NULL),'token conflict'); RETURN;
 END IF;
 UPDATE lib_resource_pool SET allocated=allocated+amt WHERE pool=pool_id AND capacity-allocated>=amt;
 PERFORM demand(FOUND,'quota');
 INSERT INTO lib_allocation VALUES(k,pool_id,op,amt,NULL);
END $$;
CREATE FUNCTION release_resource(k ident,p digest) RETURNS void LANGUAGE plpgsql AS $$
DECLARE a lib_allocation;
BEGIN
 SELECT * INTO STRICT a FROM lib_allocation WHERE token=k;
 PERFORM FROM lib_resource_pool WHERE pool=a.pool FOR UPDATE;
 UPDATE lib_allocation SET released_by=p WHERE token=k AND released_by IS NULL;
 IF FOUND THEN UPDATE lib_resource_pool SET allocated=allocated-a.amount WHERE pool=a.pool; END IF;
END $$;
CREATE FUNCTION switch_index(e bigint,g bigint,p digest) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
 PERFORM FROM lib_gate WHERE ready AND epoch=e FOR UPDATE; PERFORM demand(FOUND,'stale policy');
 UPDATE srch_generation SET state='published',proof=p WHERE gen=g AND state='building'
  AND cut=(SELECT catalog_epoch FROM lib_gate);
 PERFORM demand(FOUND,'stale index');
 UPDATE srch_generation SET state='retired' WHERE gen=(SELECT active_index FROM lib_gate);
 UPDATE lib_gate SET active_index=g;
END $$;
CREATE FUNCTION acknowledge(c ident,id ident,p digest) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
 UPDATE wrk_delivery SET ack=p WHERE consumer=c AND eid=id AND ack IS NULL;
 IF NOT FOUND THEN PERFORM demand(EXISTS(SELECT FROM wrk_delivery WHERE consumer=c AND eid=id AND ack=p),'ack conflict'); END IF;
END $$;

-- Explicit least-privilege RBAC grants across all roles.
GRANT USAGE ON SCHEMA fs TO fs_coordinator, fs_ingress, fs_standalone;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA fs TO fs_coordinator;

-- fs_coordinator SELECT (61 tables + 3 views; excludes rev_provenance, rev_training_permission, rev_training_revocation).
GRANT SELECT ON
 lib_gate, lib_audit, lib_blob, lib_tenant_blob, lib_replica, lib_document, lib_revision, lib_acquisition,
 lib_tag, lib_handler, lib_snapshot, lib_head, lib_part, lib_block, lib_anchor, lib_link,
 lib_migration_item, lib_resource_pool, lib_allocation,
 wrk_run, wrk_request, wrk_job, wrk_input, wrk_dependency, wrk_wallet, wrk_attempt, wrk_observation,
 wrk_ledger, wrk_outcome, wrk_candidate, wrk_evidence, wrk_verdict, wrk_subscriber, wrk_event,
 wrk_delivery, wrk_ocr_staging,
 pol_version, pol_history, pol_release_vote, pol_original_hold, pol_retirement, pol_finding,
 pol_influence, pol_affected_node, pol_quality_change, pol_extension_registration,
 hst_external_document, hst_external_version,
 srch_generation, srch_entry, srch_entry_stage, srch_part_chunk, srch_observation_number,
 srch_index_member, srch_cursor, srch_contribution, srch_scan, srch_scan_item,
 rev_amendment, rev_review_action, rev_reviewer,
 invalid_output, host_refs, eligible_amendment
TO fs_coordinator;

-- fs_coordinator INSERT (53 tables; excludes ingest/binding tables and admin review tables).
GRANT INSERT ON
 lib_gate, lib_audit, lib_tenant_blob, lib_tag, lib_handler, lib_snapshot, lib_head, lib_part,
 lib_block, lib_anchor, lib_link, lib_migration_item, lib_resource_pool, lib_allocation,
 wrk_run, wrk_request, wrk_job, wrk_input, wrk_dependency, wrk_wallet, wrk_attempt, wrk_observation,
 wrk_ledger, wrk_outcome, wrk_candidate, wrk_evidence, wrk_verdict, wrk_subscriber, wrk_event,
 wrk_delivery, wrk_ocr_staging,
 pol_version, pol_history, pol_release_vote, pol_original_hold, pol_retirement, pol_finding,
 pol_influence, pol_affected_node, pol_quality_change, pol_extension_registration,
 srch_generation, srch_entry, srch_entry_stage, srch_part_chunk, srch_observation_number,
 srch_index_member, srch_cursor, srch_contribution, srch_scan, srch_scan_item,
 rev_amendment, rev_review_action
TO fs_coordinator;

GRANT UPDATE ON
 lib_gate, lib_document, lib_revision, lib_blob, lib_replica, lib_handler, lib_head, lib_snapshot,
 lib_part, lib_migration_item, lib_allocation, lib_resource_pool,
 wrk_wallet, wrk_attempt, wrk_subscriber, wrk_delivery,
 srch_scan, srch_scan_item, srch_generation
TO fs_coordinator;
GRANT UPDATE(blocked) ON lib_tenant_blob TO fs_coordinator;
GRANT UPDATE(state,epoch,plan_sha) ON wrk_run TO fs_coordinator;
GRANT UPDATE(state,worker,expires,epoch,due,fence,reason,stage_result,stage_proof) ON wrk_job TO fs_coordinator;
GRANT UPDATE(withdrawn) ON pol_release_vote TO fs_coordinator;
GRANT UPDATE(released) ON pol_original_hold TO fs_coordinator;
GRANT UPDATE(completed) ON pol_retirement TO fs_coordinator;
GRANT UPDATE(state,replacement,resolution) ON pol_finding TO fs_coordinator;

GRANT DELETE ON srch_cursor, wrk_ocr_staging, srch_entry_stage TO fs_coordinator;
GRANT TRUNCATE ON wrk_ocr_staging TO fs_coordinator;

-- Standalone ingest contour (mutually exclusive with fs_ingress).
GRANT INSERT ON lib_revision, lib_acquisition, lib_document, lib_replica, lib_blob TO fs_standalone;

-- Function privileges.
REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA fs FROM PUBLIC;
GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA fs TO fs_coordinator;
REVOKE EXECUTE ON FUNCTION receive, receive_bound, host_status FROM fs_coordinator;
GRANT EXECUTE ON FUNCTION receive TO fs_standalone;
GRANT EXECUTE ON FUNCTION receive_bound, host_status TO fs_ingress;
COMMIT;
