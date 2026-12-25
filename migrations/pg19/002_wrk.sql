-- Domain wrk_: execution, billing, event delivery, and UNLOGGED OCR staging.
BEGIN;
SET LOCAL search_path=fs,pg_catalog,pg_temp;
CREATE TABLE wrk_run (
 run ident PRIMARY KEY, snap ident NOT NULL REFERENCES lib_snapshot, actor ident NOT NULL,
 profile digest NOT NULL REFERENCES lib_handler, request_sha digest UNIQUE NOT NULL, plan_sha digest,
 scope jsonb NOT NULL, epoch bigint NOT NULL, state text NOT NULL CHECK(state IN
 ('planning','active','paused','partial','complete','cancelled','failed')),
 UNIQUE(run,snap), CHECK(state NOT IN ('active','complete','partial') OR plan_sha IS NOT NULL)
);
CREATE TABLE wrk_request (
 actor ident, key ident, run ident NOT NULL REFERENCES wrk_run, PRIMARY KEY(actor,key)
);
CREATE TABLE wrk_job (
 job ident PRIMARY KEY, snap ident NOT NULL, part ident NOT NULL, run ident,
 stage text NOT NULL CHECK(stage IN ('read','ocr','analyze','verify')),
 work_sha digest UNIQUE NOT NULL, epoch bigint NOT NULL,
 state text NOT NULL CHECK(state IN ('ready','leased','waiting','reconcile','done','failed','cancelled')),
 fence bigint NOT NULL DEFAULT 0 CHECK(fence>=0), worker ident, expires timestamptz,
 stage_result text CHECK(stage_result IN ('stored','empty','gap')), stage_proof digest,
 CHECK((stage_result IS NOT NULL)=(run IS NULL AND state='done')),
 CHECK((stage_result IS NULL)=(stage_proof IS NULL)),
 due timestamptz NOT NULL DEFAULT clock_timestamp(), reason ident,
 UNIQUE(job,run), FOREIGN KEY(snap,part) REFERENCES lib_part, FOREIGN KEY(run,snap) REFERENCES wrk_run(run,snap),
 CHECK((stage IN ('read','ocr'))=(run IS NULL)), CHECK((state='leased')=(worker IS NOT NULL)),
 CHECK((worker IS NULL)=(expires IS NULL))
);
CREATE INDEX claimable ON wrk_job(due,job) WHERE state='ready';
CREATE INDEX expired ON wrk_job(expires) WHERE state='leased';
CREATE INDEX jobs_part ON wrk_job(snap,part);
CREATE INDEX jobs_run ON wrk_job(run);
CREATE UNIQUE INDEX one_read ON wrk_job(snap,part,stage) WHERE run IS NULL;
-- Вход окна известен до запуска. Тот же адрес может быть контекстом других окон.
CREATE TABLE wrk_input (
 job ident REFERENCES wrk_job, item ident, snap ident NOT NULL, ref ident NOT NULL, selector jsonb NOT NULL,
 role text NOT NULL CHECK(role IN ('target','context')), input_sha digest NOT NULL,
 PRIMARY KEY(job,item), FOREIGN KEY(snap,ref) REFERENCES lib_anchor,
 UNIQUE(job,snap,ref,input_sha), UNIQUE(job,item,role)
);
CREATE INDEX affected ON wrk_input(snap,ref);
CREATE TABLE wrk_dependency (
 job ident REFERENCES wrk_job, prior ident REFERENCES wrk_job, purpose ident NOT NULL,
 PRIMARY KEY(job,prior), CHECK(job<>prior)
);
CREATE INDEX dependents ON wrk_dependency(prior);
-- Один валютный или квотный счёт на операцию. Списание со счёта в момент резерва.
CREATE DOMAIN units AS numeric CHECK(VALUE BETWEEN 0 AND 999999999999999999999999 AND VALUE=trunc(VALUE));
CREATE TABLE wrk_wallet (
 wallet ident PRIMARY KEY, unit ident NOT NULL, ceiling units NOT NULL, remaining numeric NOT NULL,
 CHECK(remaining BETWEEN -999999999999999999999999 AND ceiling AND remaining=trunc(remaining))
);
CREATE TABLE wrk_attempt (
 id ident PRIMARY KEY, job ident NOT NULL REFERENCES wrk_job, seq integer NOT NULL CHECK(seq>0),
 channel digest NOT NULL REFERENCES lib_handler, connection ident NOT NULL, send_key ident NOT NULL,
 bundle digest NOT NULL, epoch bigint NOT NULL, fence bigint NOT NULL,
 wallet ident NOT NULL REFERENCES wrk_wallet, held units NOT NULL, settled units, bill_proof digest,
 funding text NOT NULL CHECK(funding IN ('held','frozen','released','settled')),
 transport text NOT NULL CHECK(transport IN ('reserved','armed','accepted','unknown','received','not_sent','terminal')),
 validation text NOT NULL CHECK(validation IN ('pending','invalid','denied','accepted','incomplete')),
 grant_sha digest, remote_id ident, request_hash digest, requested_model ident NOT NULL, reported_model ident,
 receipt_sha digest, response_sha digest, output_ref ident, recovery_until timestamptz,
 UNIQUE(job,seq), UNIQUE(connection,send_key), UNIQUE(connection,remote_id), UNIQUE(id,job),
 CHECK((funding='settled')=(settled IS NOT NULL)), CHECK(funding NOT IN ('released','settled') OR bill_proof IS NOT NULL),
 CHECK(funding<>'released' OR transport='not_sent'), CHECK(transport<>'not_sent' OR funding='released'),
 CHECK(validation<>'accepted' OR (response_sha IS NOT NULL AND transport='terminal' AND receipt_sha IS NOT NULL))
);
CREATE UNIQUE INDEX one_active ON wrk_attempt(job) WHERE transport NOT IN ('terminal','not_sent')
 OR funding IN ('held','frozen');
CREATE INDEX inspect_due ON wrk_attempt(recovery_until) WHERE funding IN ('held','frozen');
CREATE TABLE wrk_observation (
 attempt ident REFERENCES wrk_attempt, proof digest, kind ident NOT NULL, seen timestamptz NOT NULL DEFAULT clock_timestamp(),
 facts jsonb NOT NULL CHECK(jsonb_typeof(facts)='object'), PRIMARY KEY(attempt,proof),
 CHECK(kind NOT IN ('upload.armed','cleanup.armed') OR
   (facts ? 'slot' AND jsonb_typeof(facts->'slot')='string' AND facts->>'slot' ~ '^(0|[1-9][0-9]{0,3})$'))
);
CREATE UNIQUE INDEX once_per_step ON wrk_observation(attempt,kind,
 (CASE WHEN kind='call.armed' THEN '0' ELSE facts->>'slot' END))
 WHERE kind IN ('upload.armed','call.armed','cleanup.armed');
CREATE TABLE wrk_ledger (
 entry ident PRIMARY KEY, attempt ident NOT NULL REFERENCES wrk_attempt,
 kind text NOT NULL CHECK(kind IN ('hold','release','settle','adjust')), delta numeric NOT NULL,
 proof digest NOT NULL, ts timestamptz NOT NULL DEFAULT clock_timestamp(),
 UNIQUE(attempt,kind,proof), CHECK(delta=trunc(delta) AND abs(delta)<=999999999999999999999999)
);
CREATE UNIQUE INDEX single_hold ON wrk_ledger(attempt) WHERE kind='hold';
CREATE UNIQUE INDEX single_close ON wrk_ledger(attempt) WHERE kind IN ('release','settle');
-- Один исход на цель в этом задании. Повторный разбор пропуска создаёт следующее задание.
CREATE TABLE wrk_outcome (
 job ident, item ident, role text NOT NULL DEFAULT 'target' CHECK(role='target'), attempt ident,
 state text NOT NULL CHECK(state IN ('candidate','empty','gap','disputed')),
 reason ident, proof digest NOT NULL, PRIMARY KEY(job,item),
 FOREIGN KEY(job,item,role) REFERENCES wrk_input(job,item,role), FOREIGN KEY(attempt,job) REFERENCES wrk_attempt(id,job),
 CHECK(state='candidate' OR reason IS NOT NULL)
);
CREATE TABLE wrk_candidate (
 id ident PRIMARY KEY, job ident NOT NULL, item ident NOT NULL, payload jsonb NOT NULL,
 method digest NOT NULL, confidence numeric CHECK(confidence BETWEEN 0 AND 1),
 FOREIGN KEY(job,item) REFERENCES wrk_outcome, UNIQUE(id,job)
);
CREATE INDEX by_target ON wrk_candidate(job,item);
CREATE TABLE wrk_evidence (
 id ident, job ident, item ident, use_as ident, quote_sha digest NOT NULL,
 PRIMARY KEY(id,item,use_as), FOREIGN KEY(id,job) REFERENCES wrk_candidate(id,job),
 FOREIGN KEY(job,item) REFERENCES wrk_input
);
CREATE TABLE wrk_verdict (
 id ident PRIMARY KEY, candidate ident NOT NULL REFERENCES wrk_candidate, reviewer ident NOT NULL,
 method digest NOT NULL, lineage digest NOT NULL, proof digest NOT NULL, decision text NOT NULL
 CHECK(decision IN ('confirmed','disputed','rejected','unresolved')), ts timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX review_candidate ON wrk_verdict(candidate,ts);
CREATE TABLE wrk_subscriber (
 consumer ident PRIMARY KEY, active boolean NOT NULL, wire_version smallint NOT NULL CHECK(wire_version IN (1,2)),
 shadow boolean GENERATED ALWAYS AS (wire_version=1) STORED,
 event_kinds text[] NOT NULL CHECK(cardinality(event_kinds)>0 AND array_position(event_kinds,NULL) IS NULL
 AND event_kinds <@ ARRAY['revision.added','revision.revoked','block.stored','snapshot.sealed','head.promoted','run.updated','quality.changed']
 AND 'revision.revoked'=ANY(event_kinds) AND (('quality.changed'=ANY(event_kinds))=(wire_version=2)))
);
CREATE TABLE wrk_event (
 head_generation bigint,
 eid ident PRIMARY KEY, rev ident NOT NULL REFERENCES lib_revision, snap ident, part ident, n integer, run ident,
 kind text NOT NULL CHECK(kind IN ('revision.added','revision.revoked','block.stored','snapshot.sealed','head.promoted','run.updated','quality.changed')),
 epoch bigint NOT NULL, ts timestamptz NOT NULL DEFAULT clock_timestamp(), proof digest NOT NULL,
 FOREIGN KEY(snap,rev) REFERENCES lib_snapshot(snap,rev), FOREIGN KEY(snap,part,n) REFERENCES lib_block,
 FOREIGN KEY(run,snap) REFERENCES wrk_run(run,snap),
 CHECK((snap IS NULL)=(kind IN ('revision.added','revision.revoked'))),
 CHECK((part IS NOT NULL)=(kind='block.stored') AND (n IS NOT NULL)=(kind='block.stored')),
 CHECK((run IS NOT NULL)=(kind='run.updated'))
);
CREATE UNIQUE INDEX block_event ON wrk_event(snap,part,n) WHERE kind='block.stored';
CREATE UNIQUE INDEX seal_event ON wrk_event(snap) WHERE kind='snapshot.sealed';
CREATE TABLE wrk_delivery (
 consumer ident REFERENCES wrk_subscriber, eid ident REFERENCES wrk_event, due timestamptz NOT NULL DEFAULT clock_timestamp(),
 ack digest, PRIMARY KEY(consumer,eid)
);
CREATE INDEX pending ON wrk_delivery(consumer,due,eid) WHERE ack IS NULL;
CREATE INDEX event_deliveries ON wrk_delivery(eid);
-- Zero-WAL temporary staging table for intermediate OCR batches (cleared via TRUNCATE).
CREATE UNLOGGED TABLE wrk_ocr_staging (
 snap ident NOT NULL,
 part ident NOT NULL,
 page_no integer NOT NULL CHECK (page_no >= 1),
 seq integer NOT NULL CHECK (seq >= 0),
 payload jsonb NOT NULL,
 created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 PRIMARY KEY (snap, part, page_no, seq)
);
COMMIT;
