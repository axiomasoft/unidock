-- Только в БД примера потребителя, на своём соединении.
BEGIN;
DO $$ BEGIN IF current_setting('server_version_num')::int/10000<>19 THEN RAISE EXCEPTION '19'; END IF; END $$;
CREATE SCHEMA sink;
SET LOCAL search_path=sink,pg_catalog;
CREATE TABLE inbox (
 space uuid,
 incarnation_id uuid NOT NULL DEFAULT '00000000-0000-0000-0000-000000000000'::uuid,
 consumer text,
 eid text,
 event_sha bytea NOT NULL CHECK(octet_length(event_sha)=32),
 outcome text NOT NULL CHECK(outcome IN ('applied','denied','stale','revoked')),
 PRIMARY KEY(space,incarnation_id,consumer,eid)
);
CREATE TABLE effect (
 space uuid,
 incarnation_id uuid NOT NULL DEFAULT '00000000-0000-0000-0000-000000000000'::uuid,
 consumer text,
 eid text NOT NULL,
 gen bigint NOT NULL CHECK(gen>0),
 logical_key text NOT NULL,
 result_ref text NOT NULL,
 state text NOT NULL DEFAULT 'active' CHECK(state IN ('active','revoked')),
 PRIMARY KEY(space,incarnation_id,consumer,logical_key,gen),
 FOREIGN KEY(space,incarnation_id,consumer,eid) REFERENCES inbox
);
-- Monotonicity guard: once a logical_key enters terminal 'revoked', it can never return to 'active'.
CREATE FUNCTION forbid_revoked_exit() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF TG_OP='UPDATE' AND OLD.state='revoked' AND NEW.state<>'revoked' THEN
  RAISE EXCEPTION 'terminal revoked state';
 END IF;
 IF NEW.state<>'revoked' AND EXISTS(
   SELECT FROM effect e
   WHERE (e.space,e.incarnation_id,e.consumer,e.logical_key)=
         (NEW.space,NEW.incarnation_id,NEW.consumer,NEW.logical_key)
     AND e.state='revoked'
 ) THEN
  RAISE EXCEPTION 'terminal revoked state';
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER effect_monotonic_revoked
 BEFORE INSERT OR UPDATE ON effect
 FOR EACH ROW EXECUTE FUNCTION forbid_revoked_exit();

CREATE FUNCTION apply(
 s uuid,
 c text,
 e text,
 h bytea,
 status text,
 k text,
 r text,
 g bigint,
 inc uuid DEFAULT '00000000-0000-0000-0000-000000000000'::uuid,
 eff_state text DEFAULT NULL
)
 RETURNS text LANGUAGE plpgsql AS $$
DECLARE
 seen inbox;
 resolved_state text;
BEGIN
 INSERT INTO inbox(space,incarnation_id,consumer,eid,event_sha,outcome)
 VALUES(s,inc,c,e,h,status) ON CONFLICT DO NOTHING;
 IF NOT FOUND THEN
  SELECT * INTO STRICT seen FROM inbox WHERE (space,incarnation_id,consumer,eid)=(s,inc,c,e);
  IF seen.event_sha<>h THEN RAISE EXCEPTION 'event conflict'; END IF;
  RETURN seen.outcome;
 END IF;
 IF status IN ('applied','revoked') THEN
  resolved_state:=coalesce(eff_state,CASE WHEN r='revision.revoked' OR status='revoked' THEN 'revoked' ELSE 'active' END);
  INSERT INTO effect(space,incarnation_id,consumer,eid,gen,logical_key,result_ref,state)
  VALUES(s,inc,c,e,g,k,r,resolved_state) ON CONFLICT DO NOTHING;
  IF NOT FOUND AND NOT EXISTS(
    SELECT FROM effect WHERE (space,incarnation_id,consumer,logical_key,gen,result_ref)=(s,inc,c,k,g,r)
  ) THEN RAISE EXCEPTION 'effect conflict'; END IF;
 END IF;
 RETURN status;
END $$;
CREATE VIEW latest_effect AS SELECT DISTINCT ON (space,incarnation_id,consumer,logical_key) *
 FROM effect ORDER BY space,incarnation_id,consumer,logical_key,gen DESC;
REVOKE ALL ON SCHEMA sink FROM PUBLIC;
COMMIT;

-- The local ban and its durable outbox are one row. Subject-specific labels
-- stay in the consumer database. Only the proof is sent to the library.
BEGIN;
SET LOCAL search_path=sink,pg_catalog;
CREATE TABLE feedback (
 space uuid, consumer text, command text, eid text NOT NULL, output_id text NOT NULL,
 evidence jsonb NOT NULL, corrected jsonb NOT NULL, proof bytea NOT NULL CHECK(octet_length(proof)=32),
 incarnation_id uuid NOT NULL DEFAULT '00000000-0000-0000-0000-000000000000'::uuid,
 PRIMARY KEY(space,consumer,command),
 FOREIGN KEY(space,incarnation_id,consumer,eid) REFERENCES inbox
);
-- Keep positional 8-column INSERTs compatible when a single incarnation owns the event.
CREATE FUNCTION fill_feedback_incarnation() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE found_inc uuid;
BEGIN
 IF NEW.incarnation_id='00000000-0000-0000-0000-000000000000'::uuid THEN
  SELECT incarnation_id INTO found_inc FROM inbox
  WHERE (space,consumer,eid)=(NEW.space,NEW.consumer,NEW.eid)
  ORDER BY incarnation_id DESC LIMIT 1;
  IF FOUND THEN NEW.incarnation_id:=found_inc; END IF;
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER feedback_incarnation
 BEFORE INSERT ON feedback
 FOR EACH ROW EXECUTE FUNCTION fill_feedback_incarnation();

CREATE TABLE revised (
 space uuid, consumer text, command text, version text NOT NULL, result jsonb NOT NULL,
 resolved_by text NOT NULL,
 incarnation_id uuid NOT NULL DEFAULT '00000000-0000-0000-0000-000000000000'::uuid,
 PRIMARY KEY(space,consumer,command),
 FOREIGN KEY(space,consumer,command) REFERENCES feedback,
 FOREIGN KEY(space,incarnation_id,consumer,resolved_by) REFERENCES inbox(space,incarnation_id,consumer,eid)
);
CREATE VIEW pending_feedback AS
 SELECT f.* FROM feedback f LEFT JOIN revised r USING(space,consumer,command)
 WHERE r.version IS NULL;
COMMIT;
