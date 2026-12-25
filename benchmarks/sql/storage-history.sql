-- Operator-only fixture, in the disposable installation. The artificial
-- history has no host bindings, work, search entries or application grants.
BEGIN;
CREATE TEMP TABLE batch ON COMMIT DROP AS
SELECT i, 'hist'||i AS id, 'sample'||((i-1)/100+1) AS object,
       (i-1) % :levels AS depth
FROM generate_series(:lo,:hi) i;
INSERT INTO lib_blob
SELECT sha256(convert_to(object,'UTF8')),length(object),false
FROM batch WHERE i%100=1;
INSERT INTO lib_replica
SELECT 'lab',object,'1',sha256(convert_to(object,'UTF8')),'managed',now(),'infinity','held'
FROM batch WHERE i%100=1;
INSERT INTO lib_document SELECT id FROM batch;
INSERT INTO lib_revision(rev,doc,version_no,parent,entry_no,depth,acl,sha,availability,retain_to)
SELECT id,id,1,CASE WHEN depth>0 THEN 'hist'||(i-1) END,
       CASE WHEN depth>0 THEN 0 END,depth,'acl',sha256(convert_to(object,'UTF8')),'held','infinity'
FROM batch;
INSERT INTO lib_acquisition(source,delivery_key,request_sha,rev,retain_to,source_proof)
SELECT 'lab',id||'-'||k,sha256(convert_to(id,'UTF8')),id,'infinity','{}'
FROM batch CROSS JOIN generate_series(1,:copies) k;
INSERT INTO lib_snapshot(snap,rev,reader,build_key,state,inventory)
SELECT id,id,spec,sha256(convert_to(id,'UTF8')),'building','unknown'
FROM batch CROSS JOIN lib_handler WHERE kind='reader' AND status='enabled';
UPDATE lib_snapshot SET state='sealed',inventory='complete',expected=0,
 manifest=sha256('empty'),inventory_proof=sha256('empty') WHERE state='building' AND snap IN (SELECT id FROM batch);
COMMIT;
