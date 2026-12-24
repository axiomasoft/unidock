-- Синтетические данные для временного кластера. В конце всё откатывается.
BEGIN;
SET LOCAL search_path = fs, pg_catalog;
INSERT INTO workspace(space) VALUES ('a'), ('b');
INSERT INTO blob(space, sha, bytes, object_key, object_version, verified_at)
VALUES ('a', sha256('test'::bytea), 4, 'test', 'v1', now());
INSERT INTO document VALUES ('a','book'), ('b','other');
INSERT INTO revision(space, rev, doc, version_no, availability, acl_ref, sha)
VALUES ('a',1,'book',1,'held','allowed',sha256('test'::bytea));
INSERT INTO receipt(space, source_key, request_sha, rev)
VALUES ('a','req',sha256('input'::bytea),1);
INSERT INTO snapshot(space,snap,rev,reader_spec,inventory,state)
VALUES ('a',1,1,'reader-v1','complete','building'), ('a',2,1,'reader-v2','unknown','building');
INSERT INTO part(space,snap,part_key,ordinal,kind,locator,status)
VALUES ('a',1,'p1',1,'page','{"page":1}','stored');
INSERT INTO block VALUES ('a',1,'p1',0,'raw',4,sha256('test'::bytea),'test',now());
INSERT INTO anchor VALUES ('a',1,'addr','p1',0,'{"line":1}');
INSERT INTO search_entry VALUES ('a',1,'addr',1,'Проверка');
UPDATE snapshot SET state='sealed',manifest_sha=sha256('manifest'::bytea) WHERE snap=1;
INSERT INTO scan VALUES ('a',1,sha256('query'::bytea),'subject-1',1,'active');
INSERT INTO scan_item VALUES ('a',1,1,'p1',1,'pending');
INSERT INTO profile VALUES ('a','inspect',1,'{}');
INSERT INTO run VALUES ('a',1,1,'inspect',1,'op',sha256('input'::bytea),1,'active');
INSERT INTO job(space,job_id,snap,part_key,run_id,stage,task_key,target,status)
VALUES ('a',1,1,'p1',1,'verify','job1','{}','reconcile'),
       ('a',2,1,'p1',1,'analyze','job2','{}','done');
INSERT INTO attempt(space,attempt_id,job_id,channel,input_sha,idempotency_key,state)
VALUES ('a',1,1,'fake',sha256('input'::bytea),'first','unknown');
INSERT INTO charge(space,attempt_id,currency,reserved_micros,state) VALUES ('a',1,'TEST',100,'frozen');
INSERT INTO candidate(space,run_id,snap,candidate_id,job_id,result,verification)
VALUES ('a',1,1,'c',2,'{}','pending');
INSERT INTO evidence VALUES ('a',1,1,'c',1,'addr','source');
INSERT INTO subscriber VALUES ('a','x',true),('a','y',true);
INSERT INTO event(space,event_key,rev,snap,kind,policy_epoch,payload_ref)
VALUES ('a','ev',1,1,'snapshot.sealed',1,'snap1');
INSERT INTO delivery(space,consumer,event_key)
SELECT space,consumer,'ev' FROM subscriber WHERE space='a' AND active;
INSERT INTO audit(space,actor_ref,operation,target_ref,policy_epoch,outcome)
VALUES ('a','s','read','snap1',1,'allowed');

DO $$
BEGIN
    BEGIN
        INSERT INTO receipt(space,source_key,request_sha,rev) VALUES ('b','req',sha256('i'::bytea),1);
        RAISE EXCEPTION 'cross-workspace reference allowed';
    EXCEPTION WHEN foreign_key_violation THEN NULL;
    END;
    BEGIN
        INSERT INTO receipt(space,source_key,request_sha,rev) VALUES ('a','req',sha256('new'::bytea),1);
        RAISE EXCEPTION 'duplicate source key allowed';
    EXCEPTION WHEN unique_violation THEN NULL;
    END;
    BEGIN
        UPDATE snapshot SET state='sealed',manifest_sha=sha256('m'::bytea) WHERE snap=2;
        RAISE EXCEPTION 'unknown inventory sealed';
    EXCEPTION WHEN check_violation THEN NULL;
    END;
    BEGIN
        INSERT INTO block VALUES ('a',1,'p1',0,'raw',1,sha256('x'::bytea),'x',now());
        RAISE EXCEPTION 'conflicting block inserted';
    EXCEPTION WHEN unique_violation THEN NULL;
    END;
    BEGIN
        INSERT INTO evidence VALUES ('a',1,1,'c',2,'addr','invalid');
        RAISE EXCEPTION 'source anchor from wrong snapshot';
    EXCEPTION WHEN foreign_key_violation THEN NULL;
    END;
    BEGIN
        INSERT INTO attempt(space,attempt_id,job_id,channel,input_sha,idempotency_key,state)
        VALUES ('a',2,1,'other',sha256('input'::bytea),'second','reserved');
        RAISE EXCEPTION 'second unresolved attempt';
    EXCEPTION WHEN unique_violation THEN NULL;
    END;
    BEGIN
        UPDATE charge SET state='released' WHERE attempt_id=1;
        RAISE EXCEPTION 'release without evidence';
    EXCEPTION WHEN check_violation THEN NULL;
    END;
    BEGIN
        UPDATE candidate SET confidence=0.98;
        RAISE EXCEPTION 'confidence without method';
    EXCEPTION WHEN check_violation THEN NULL;
    END;
    BEGIN
        UPDATE job SET status='leased' WHERE job_id=1;
        RAISE EXCEPTION 'lease without owner';
    EXCEPTION WHEN check_violation THEN NULL;
    END;
    IF (SELECT count(*) FROM delivery WHERE ack_at IS NULL) <> 2 THEN
        RAISE EXCEPTION 'missing subscriber';
    END IF;
    IF (SELECT count(*) FROM search_entry WHERE to_tsvector('simple',body)
            @@ plainto_tsquery('simple','проверка')) <> 1 THEN
        RAISE EXCEPTION 'search miss';
    END IF;
END $$;
SELECT 'OK constraints=9, deliveries=2, indexed_text_match=1';
ROLLBACK;
