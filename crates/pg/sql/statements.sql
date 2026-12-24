-- Прототип именованных запросов Rust. Внутри одной транзакции прикладного вызова.
-- Подготавливать на каждом соединении с SET search_path=fs,pg_catalog.
PREPARE unavailable(ident,ident,bigint,ident,int,smallint,ident,text,ident,timestamptz,bytea) AS
 INSERT INTO revision(rev,doc,version_no,parent,entry_no,depth,acl,availability,reason,retain_to,name_bytes)
 VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11);
PREPARE receipt(ident,ident,digest,ident,jsonb,timestamptz) AS
 INSERT INTO acquisition(source,delivery_key,request_sha,rev,source_proof,retain_to) VALUES($1,$2,$3,$4,$5,$6);
PREPARE handler_add(digest,ident,ident,text,jsonb) AS
 INSERT INTO handler VALUES($1,$2,$3,$4,$5,'staged');
PREPARE handler_change(digest,text,text) AS
 UPDATE handler SET status=$3 WHERE spec=$1 AND status=$2 AND ($2,$3) IN
 (('staged','enabled'),('enabled','draining'),('draining','disabled'),('enabled','disabled')) RETURNING spec;
PREPARE start_snapshot(ident,ident,digest,digest) AS
 INSERT INTO snapshot(snap,rev,reader,build_key,state,inventory) VALUES($1,$2,$3,$4,'building','unknown');
PREPARE plan_part(ident,ident,bigint,jsonb,ident) AS
 INSERT INTO part(snap,part,ordinal,locator,acl,state) VALUES($1,$2,$3,$4,$5,'pending');
PREPARE schedule(ident,ident,ident,ident,text,digest,bigint) AS
 INSERT INTO job(job,snap,part,run,stage,work_sha,epoch,state) VALUES($1,$2,$3,$4,$5,$6,$7,'ready');
PREPARE plan_input(ident,ident,ident,ident,jsonb,text,digest) AS INSERT INTO input VALUES($1,$2,$3,$4,$5,$6,$7);
PREPARE depends(ident,ident,ident) AS INSERT INTO dependency VALUES($1,$2,$3);
PREPARE relate(ident,ident,ident,ident,ident,digest,numeric) AS INSERT INTO link VALUES($1,$2,$3,$4,$5,$6,$7);
PREPARE get_block(ident,ident,ident,ident) AS
 SELECT b.*,a.locator,p.acl FROM snapshot s JOIN anchor a USING(snap) JOIN block b USING(snap,part,n)
 JOIN part p USING(snap,part)
 WHERE s.snap=$1 AND s.rev=$2 AND a.part=$3 AND a.ref=$4 AND s.state='sealed' AND path_ok(s.rev) AND readable(s.snap,a.ref);
PREPARE mark(ident,ident,ident,text,ident,digest) AS
 INSERT INTO outcome(job,item,attempt,state,reason,proof) VALUES($1,$2,$3,$4,$5,$6);
PREPARE propose(ident,ident,ident,jsonb,digest,numeric) AS INSERT INTO candidate VALUES($1,$2,$3,$4,$5,$6);
PREPARE cite(ident,ident,ident,ident,digest) AS INSERT INTO evidence VALUES($1,$2,$3,$4,$5);
PREPARE review_value(ident,ident,ident,digest,digest,digest,text) AS
 INSERT INTO verdict(id,candidate,reviewer,method,lineage,proof,decision) VALUES($1,$2,$3,$4,$5,$6,$7);
PREPARE finish_local(ident,ident,bigint,bigint) AS
 UPDATE job j SET state='done',worker=NULL,expires=NULL WHERE job=$1 AND worker=$2 AND fence=$3 AND epoch=$4
  AND state='leased' AND expires>clock_timestamp() AND eligible(j.job,$4)
  AND NOT EXISTS(SELECT FROM attempt WHERE job=j.job)
  AND NOT EXISTS(SELECT FROM input i LEFT JOIN outcome o USING(job,item)
    WHERE i.job=j.job AND i.role='target' AND o.proof IS NULL) RETURNING j.job;
PREPARE state_run(ident,text,text,bigint) AS
 UPDATE run SET state=$3 WHERE run=$1 AND state=$2 AND epoch=$4 AND ($2,$3) IN
 (('active','paused'),('paused','active'),('active','partial'),('active','complete'),('active','failed'),('planning','failed'))
 AND ($3<>'complete' OR (NOT EXISTS(SELECT FROM job WHERE run=$1 AND state<>'done')
  AND NOT EXISTS(SELECT FROM outcome JOIN job USING(job) WHERE run=$1 AND outcome.state IN ('gap','disputed'))))
 RETURNING run;
PREPARE publish(ident,ident,ident,ident,text,bigint,digest) AS
 INSERT INTO event(eid,rev,snap,run,kind,epoch,proof) VALUES($1,$2,$3,$4,$5,$6,$7);
PREPARE pending_events(ident,int) AS
 SELECT d.eid,e.kind,e.epoch,e.proof FROM delivery d JOIN event e USING(eid) JOIN subscriber s USING(consumer)
 WHERE d.consumer=$1 AND s.active AND d.ack IS NULL AND d.due<=clock_timestamp()
 ORDER BY d.due,d.eid LIMIT $2;
PREPARE stage_entry(bigint,ident,ident,int,text,jsonb) AS
 INSERT INTO search_entry SELECT gen,$2,$3,$4,$5,$6 FROM generation WHERE gen=$1 AND state='building' FOR SHARE;
-- $7 = текущие доступные revision, $8 = разрешённые индексированные snap из полного среза.
-- Выбор версии до FTS, никогда по наличию совпадения. Допуск ref проверяет координатор до выдачи.
PREPARE hits(bigint,text,ident,ident,int,int,ident[],ident[]) AS
 WITH usable AS (
 SELECT DISTINCT ON (r.doc) r.doc,r.version_no,s.snap FROM revision r JOIN head h USING(rev)
 JOIN snapshot s USING(rev,snap) WHERE path_ok(r.rev) AND r.rev=ANY($7) AND s.snap=ANY($8)
 AND s.state='sealed' AND readable(s.snap) ORDER BY r.doc,r.version_no DESC)
 SELECT t.snap,t.ref,t.fragment,EXISTS(SELECT FROM revision later WHERE later.doc=u.doc
    AND later.rev=ANY($7) AND later.version_no>u.version_no) AS unindexed_latest
 FROM search_entry t JOIN usable u USING(snap) WHERE gen=$1 AND gen=(SELECT active_index FROM gate)
 AND readable(t.snap,t.ref) AND to_tsvector('simple',body) @@ plainto_tsquery('simple',$2)
 AND ($3 IS NULL OR (t.snap,t.ref,t.fragment)>($3,$4,$5))
 ORDER BY t.snap,t.ref,t.fragment LIMIT $6;
PREPARE scan_next(bigint,ident,ident,int,ident[]) AS SELECT * FROM scan_next($1,$2,$3,$4,$5);
PREPARE scan_gap(ident,bigint,text,ident) AS
 UPDATE scan_item SET state=$3,reason=$4 WHERE scan=$1 AND pos=$2 AND $3 IN ('error','denied','missing')
 AND state IN ('pending','error') RETURNING pos;
PREPARE scan_close(ident) AS UPDATE scan SET state='closed' WHERE scan=$1 AND state='active'
 AND NOT EXISTS(SELECT FROM scan_item WHERE scan=$1 AND state='pending') RETURNING scan;
PREPARE refresh_gate(bigint,ident,boolean) AS
 UPDATE gate SET epoch=epoch+1,watermark=$2,ready=$3,catalog_epoch=catalog_epoch+1 WHERE epoch=$1 RETURNING epoch;
PREPARE block_blob(digest) AS UPDATE blob SET blocked=true WHERE sha=$1 AND NOT blocked RETURNING sha;
PREPARE revoke_doc(ident) AS UPDATE document SET revoked=true WHERE doc=$1 AND NOT revoked RETURNING doc;
PREPARE audit_action(ident,ident,ident,ident,bigint,digest) AS
 INSERT INTO audit(actor,action,object_id,decision,epoch,proof) VALUES($1,$2,$3,$4,$5,$6);
PREPARE stage_migration(ident,ident,ident,digest,ident,ident) AS
 INSERT INTO migration_item(batch,external_id,source_cut,origin_hash,old_ref,rev,outcome)
 VALUES($1,$2,$3,$4,$5,$6,'queued');
PREPARE migration_done(ident,ident,digest,ident,text,digest) AS
 UPDATE migration_item SET new_snap=$4,outcome=$5,evidence=$6
 WHERE batch=$1 AND external_id=$2 AND origin_hash=$3 AND outcome='queued' RETURNING external_id;
-- Переходы под gate. Обновления с RETURNING требуют ровно 1 строки или разбора предыдущей квитанции.
PREPARE suspend_job(ident,ident,bigint,bigint,ident) AS
 UPDATE job q SET state='waiting',reason=$5,worker=NULL,expires=NULL
 WHERE job=$1 AND worker=$2 AND fence=$3 AND epoch=$4 AND expires>clock_timestamp() AND state='leased'
 AND NOT EXISTS(SELECT FROM attempt a WHERE a.job=q.job AND a.transport<>'not_sent') RETURNING job;
PREPARE resume_job(ident,bigint,bigint) AS
 UPDATE job q SET state='ready',epoch=$3,reason=NULL,due=clock_timestamp()
 WHERE job=$1 AND epoch=$2 AND state IN ('ready','waiting')
 AND EXISTS(SELECT FROM gate WHERE ready AND epoch=$3)
 AND EXISTS(SELECT FROM snapshot s WHERE s.snap=q.snap AND path_ok(s.rev))
 AND NOT EXISTS(SELECT FROM attempt a WHERE a.job=q.job AND a.transport<>'not_sent') RETURNING job;
PREPARE renew_run(ident,bigint,bigint) AS
 UPDATE run SET epoch=$3 WHERE run=$1 AND epoch=$2 AND state IN ('planning','active','paused')
 AND EXISTS(SELECT FROM gate WHERE ready AND epoch=$3) RETURNING run;
PREPARE renew_scan(ident,ident,bigint,bigint) AS
 UPDATE scan SET epoch=$4 WHERE scan=$1 AND actor=$2 AND state='active' AND epoch=$3
 AND EXISTS(SELECT FROM gate WHERE ready AND epoch=$4) RETURNING scan;
PREPARE abort_snapshot(ident,ident) AS
 UPDATE snapshot SET state='failed',reason=$2 WHERE snap=$1 AND state='building' RETURNING snap;
PREPARE change_replica(ident,ident,ident) AS
 UPDATE replica SET state='lost' WHERE (store,object_id,ver)=($1,$2,$3) AND state='held' RETURNING sha;
PREPARE add_index(digest) AS
 INSERT INTO generation(recipe,cut,state) SELECT $1,catalog_epoch,'building' FROM gate WHERE ready RETURNING gen;
PREPARE retry_delivery(ident,ident,timestamptz) AS
 UPDATE delivery SET due=$3 WHERE consumer=$1 AND eid=$2 AND ack IS NULL RETURNING eid;
PREPARE status_ingest(ident,ident,digest) AS
 SELECT rev,received_at FROM acquisition WHERE source=$1 AND delivery_key=$2 AND request_sha=$3 AND path_ok(rev);
PREPARE visible_tag_changes(ident,ident,ident) AS
 SELECT * FROM (SELECT DISTINCT ON (rev,namespace,label,author,visibility) *
 FROM tag WHERE doc=$1 AND EXISTS(SELECT FROM document d WHERE d.doc=$1 AND NOT d.revoked) AND (rev IS NULL OR (rev=$2 AND path_ok(rev)))
 AND (visibility='shared' OR author=$3)
 ORDER BY rev,namespace,label,author,visibility,seq DESC) x WHERE present;
PREPARE scan_counts(ident) AS
 SELECT part IS NULL AS is_revision,state,count(*) FROM scan_item WHERE scan=$1 GROUP BY 1,2;
PREPARE settle_check AS
 SELECT w.wallet FROM wallet w LEFT JOIN attempt a ON w.wallet=a.wallet LEFT JOIN ledger l ON l.attempt=a.id
 GROUP BY w.wallet HAVING w.ceiling+coalesce(sum(l.delta),0)<>w.remaining;
PREPARE resolve_event(ident,ident) AS
 SELECT e.*,h.snap AS current_head FROM event e JOIN delivery d USING(eid) JOIN subscriber s USING(consumer)
 LEFT JOIN head h USING(rev) WHERE d.consumer=$1 AND s.active AND e.eid=$2;
