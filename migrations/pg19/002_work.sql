BEGIN;
SET LOCAL search_path=fs,pg_catalog,pg_temp;
CREATE TABLE run (
 run ident PRIMARY KEY, snap ident NOT NULL REFERENCES snapshot, actor ident NOT NULL,
 profile digest NOT NULL REFERENCES handler, request_sha digest UNIQUE NOT NULL, plan_sha digest,
 scope jsonb NOT NULL, epoch bigint NOT NULL, state text NOT NULL CHECK(state IN
 ('planning','active','paused','partial','complete','cancelled','failed')),
 UNIQUE(run,snap), CHECK(state NOT IN ('active','complete','partial') OR plan_sha IS NOT NULL)
);
CREATE TABLE request (
 actor ident, key ident, run ident NOT NULL REFERENCES run, PRIMARY KEY(actor,key)
);
CREATE TABLE job (
 job ident PRIMARY KEY, snap ident NOT NULL, part ident NOT NULL, run ident,
 stage text NOT NULL CHECK(stage IN ('read','ocr','analyze','verify')),
 work_sha digest UNIQUE NOT NULL, epoch bigint NOT NULL,
 state text NOT NULL CHECK(state IN ('ready','leased','waiting','reconcile','done','failed','cancelled')),
 fence bigint NOT NULL DEFAULT 0 CHECK(fence>=0), worker ident, expires timestamptz,
 stage_result text CHECK(stage_result IN ('stored','empty','gap')), stage_proof digest,
 CHECK((stage_result IS NOT NULL)=(run IS NULL AND state='done')),
 CHECK((stage_result IS NULL)=(stage_proof IS NULL)),
 due timestamptz NOT NULL DEFAULT clock_timestamp(), reason ident,
 UNIQUE(job,run), FOREIGN KEY(snap,part) REFERENCES part, FOREIGN KEY(run,snap) REFERENCES run(run,snap),
 CHECK((stage IN ('read','ocr'))=(run IS NULL)), CHECK((state='leased')=(worker IS NOT NULL)),
 CHECK((worker IS NULL)=(expires IS NULL))
);
CREATE INDEX claimable ON job(due,job) WHERE state='ready';
CREATE INDEX expired ON job(expires) WHERE state='leased';
CREATE INDEX jobs_part ON job(snap,part);
CREATE INDEX jobs_run ON job(run);
-- Вход окна известен до запуска. Тот же адрес может быть контекстом других окон.
CREATE TABLE input (
 job ident REFERENCES job, item ident, snap ident NOT NULL, ref ident NOT NULL, selector jsonb NOT NULL,
 role text NOT NULL CHECK(role IN ('target','context')), input_sha digest NOT NULL,
 PRIMARY KEY(job,item), FOREIGN KEY(snap,ref) REFERENCES anchor,
 UNIQUE(job,snap,ref,input_sha), UNIQUE(job,item,role)
);
CREATE INDEX affected ON input(snap,ref);
CREATE TABLE dependency (
 job ident REFERENCES job, prior ident REFERENCES job, purpose ident NOT NULL,
 PRIMARY KEY(job,prior), CHECK(job<>prior)
);
CREATE INDEX dependents ON dependency(prior);
-- Один валютный или квотный счёт на операцию. Списание со счёта в момент резерва.
CREATE DOMAIN units AS numeric CHECK(VALUE BETWEEN 0 AND 999999999999999999999999 AND VALUE=trunc(VALUE));
CREATE TABLE wallet (
 wallet ident PRIMARY KEY, unit ident NOT NULL, ceiling units NOT NULL, remaining numeric NOT NULL,
 CHECK(remaining BETWEEN -999999999999999999999999 AND ceiling AND remaining=trunc(remaining))
);
CREATE TABLE attempt (
 id ident PRIMARY KEY, job ident NOT NULL REFERENCES job, seq integer NOT NULL CHECK(seq>0),
 channel digest NOT NULL REFERENCES handler, connection ident NOT NULL, send_key ident NOT NULL,
 bundle digest NOT NULL, epoch bigint NOT NULL, fence bigint NOT NULL,
 wallet ident NOT NULL REFERENCES wallet, held units NOT NULL, settled units, bill_proof digest,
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
CREATE UNIQUE INDEX one_active ON attempt(job) WHERE transport NOT IN ('terminal','not_sent')
 OR funding IN ('held','frozen');
CREATE INDEX inspect_due ON attempt(recovery_until) WHERE funding IN ('held','frozen');
CREATE TABLE observation (
 attempt ident REFERENCES attempt, proof digest, kind ident NOT NULL, seen timestamptz NOT NULL DEFAULT clock_timestamp(),
 facts jsonb NOT NULL CHECK(jsonb_typeof(facts)='object'), PRIMARY KEY(attempt,proof),
 CHECK(kind NOT IN ('upload.armed','cleanup.armed') OR
   (facts ? 'slot' AND jsonb_typeof(facts->'slot')='string' AND facts->>'slot' ~ '^(0|[1-9][0-9]{0,3})$'))
);
CREATE UNIQUE INDEX once_per_step ON observation(attempt,kind,
 (CASE WHEN kind='call.armed' THEN '0' ELSE facts->>'slot' END))
 WHERE kind IN ('upload.armed','call.armed','cleanup.armed');
CREATE TABLE ledger (
 entry ident PRIMARY KEY, attempt ident NOT NULL REFERENCES attempt,
 kind text NOT NULL CHECK(kind IN ('hold','release','settle','adjust')), delta numeric NOT NULL,
 proof digest NOT NULL, ts timestamptz NOT NULL DEFAULT clock_timestamp(),
 UNIQUE(attempt,kind,proof), CHECK(delta=trunc(delta) AND abs(delta)<=999999999999999999999999)
);
CREATE UNIQUE INDEX single_hold ON ledger(attempt) WHERE kind='hold';
CREATE UNIQUE INDEX single_close ON ledger(attempt) WHERE kind IN ('release','settle');
-- Один исход на цель в этом задании. Повторный разбор пропуска создаёт следующее задание.
CREATE TABLE outcome (
 job ident, item ident, role text NOT NULL DEFAULT 'target' CHECK(role='target'), attempt ident,
 state text NOT NULL CHECK(state IN ('candidate','empty','gap','disputed')),
 reason ident, proof digest NOT NULL, PRIMARY KEY(job,item),
 FOREIGN KEY(job,item,role) REFERENCES input(job,item,role), FOREIGN KEY(attempt,job) REFERENCES attempt(id,job),
 CHECK(state='candidate' OR reason IS NOT NULL)
);
CREATE TABLE candidate (
 id ident PRIMARY KEY, job ident NOT NULL, item ident NOT NULL, payload jsonb NOT NULL,
 method digest NOT NULL, confidence numeric CHECK(confidence BETWEEN 0 AND 1),
 FOREIGN KEY(job,item) REFERENCES outcome, UNIQUE(id,job)
);
CREATE INDEX by_target ON candidate(job,item);
CREATE TABLE evidence (
 id ident, job ident, item ident, use_as ident, quote_sha digest NOT NULL,
 PRIMARY KEY(id,item,use_as), FOREIGN KEY(id,job) REFERENCES candidate(id,job),
 FOREIGN KEY(job,item) REFERENCES input
);
CREATE TABLE verdict (
 id ident PRIMARY KEY, candidate ident NOT NULL REFERENCES candidate, reviewer ident NOT NULL,
 method digest NOT NULL, lineage digest NOT NULL, proof digest NOT NULL, decision text NOT NULL
 CHECK(decision IN ('confirmed','disputed','rejected','unresolved')), ts timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX review_candidate ON verdict(candidate,ts);
CREATE TABLE subscriber (
 consumer ident PRIMARY KEY, active boolean NOT NULL, wire_version smallint NOT NULL CHECK(wire_version IN (1,2)),
 shadow boolean GENERATED ALWAYS AS (wire_version=1) STORED,
 event_kinds text[] NOT NULL CHECK(cardinality(event_kinds)>0 AND array_position(event_kinds,NULL) IS NULL
 AND event_kinds <@ ARRAY['revision.added','revision.revoked','block.stored','snapshot.sealed','head.promoted','run.updated','quality.changed']
 AND 'revision.revoked'=ANY(event_kinds) AND (('quality.changed'=ANY(event_kinds))=(wire_version=2)))
);
CREATE TABLE event (
 head_generation bigint,
 eid ident PRIMARY KEY, rev ident NOT NULL REFERENCES revision, snap ident, part ident, n integer, run ident,
 kind text NOT NULL CHECK(kind IN ('revision.added','revision.revoked','block.stored','snapshot.sealed','head.promoted','run.updated')),
 epoch bigint NOT NULL, ts timestamptz NOT NULL DEFAULT clock_timestamp(), proof digest NOT NULL,
 FOREIGN KEY(snap,rev) REFERENCES snapshot(snap,rev), FOREIGN KEY(snap,part,n) REFERENCES block,
 FOREIGN KEY(run,snap) REFERENCES run(run,snap),
 CHECK((snap IS NULL)=(kind IN ('revision.added','revision.revoked'))),
 CHECK((part IS NOT NULL)=(kind='block.stored') AND (n IS NOT NULL)=(kind='block.stored')),
 CHECK((run IS NOT NULL)=(kind='run.updated'))
);
CREATE UNIQUE INDEX block_event ON event(snap,part,n) WHERE kind='block.stored';
CREATE UNIQUE INDEX seal_event ON event(snap) WHERE kind='snapshot.sealed';
CREATE TABLE delivery (
 consumer ident REFERENCES subscriber, eid ident REFERENCES event, due timestamptz NOT NULL DEFAULT clock_timestamp(),
 ack digest, PRIMARY KEY(consumer,eid)
);
CREATE INDEX pending ON delivery(consumer,due,eid) WHERE ack IS NULL;
CREATE INDEX event_deliveries ON delivery(eid);
COMMIT;
