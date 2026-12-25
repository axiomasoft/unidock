BEGIN;
SET LOCAL search_path=pg_catalog,fs,pg_temp;
INSERT INTO lib_gate (space, epoch, ready, watermark) VALUES (uuidv7(),1,true,'w1');
INSERT INTO lib_handler VALUES (sha256('worker'),'reader','1','reader','{}','enabled');
INSERT INTO lib_blob VALUES (sha256('sample'),1,false);
INSERT INTO lib_replica VALUES ('test','copy','1',sha256('sample'),'managed',now(),'infinity','held');
INSERT INTO lib_document SELECT n::text FROM generate_series(1,5000) n;
INSERT INTO lib_revision (rev,doc,version_no,depth,acl,sha,availability,retain_to)
SELECT doc,doc,1,0,'acl',sha256('sample'),'held','infinity' FROM lib_document;
INSERT INTO lib_acquisition (source,delivery_key,request_sha,rev,retain_to,received_at,source_proof)
SELECT 'test',rev,sha256('sample'),rev,'infinity',now()+rev::int*interval '1 second','{}' FROM lib_revision;
ANALYZE lib_document;
ANALYZE lib_revision;
ANALYZE lib_acquisition;
INSERT INTO lib_snapshot (snap,rev,reader,build_key,state,inventory)
SELECT rev,rev,sha256('worker'),sha256(convert_to(rev,'UTF8')),'building','unknown' FROM lib_revision WHERE rev::int BETWEEN 2 AND 4990;
UPDATE lib_snapshot SET state='sealed',inventory='complete',expected=0,manifest=sha256('empty'),inventory_proof=sha256('empty');
ANALYZE lib_snapshot;
-- One failed terminal snapshot, one interrupted build and a second receipt.
INSERT INTO lib_snapshot (snap,rev,reader,build_key,state,inventory)
VALUES ('failed','1',sha256('worker'),sha256('failed'),'building','unknown'),
       ('building','4991',sha256('worker'),sha256('building'),'building','unknown');
UPDATE lib_snapshot SET state='failed', reason='reader_failed' WHERE snap='failed';
INSERT INTO lib_acquisition (source,delivery_key,request_sha,rev,retain_to,received_at,source_proof)
VALUES ('test','duplicate',sha256('sample'),'4992','infinity',now()+interval '2 days','{}');
