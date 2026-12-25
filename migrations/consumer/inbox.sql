-- Только в БД примера потребителя, на своём соединении.
BEGIN;
DO $$ BEGIN IF current_setting('server_version_num')::int/10000<>19 THEN RAISE EXCEPTION '19'; END IF; END $$;
CREATE SCHEMA sink;
SET LOCAL search_path=sink,pg_catalog;
CREATE TABLE inbox (
 space uuid, consumer text, eid text, event_sha bytea NOT NULL CHECK(octet_length(event_sha)=32),
 outcome text NOT NULL CHECK(outcome IN ('applied','denied','stale')),
 PRIMARY KEY(space,consumer,eid)
);
CREATE TABLE effect (
 space uuid,consumer text, eid text NOT NULL, gen bigint NOT NULL CHECK(gen>0), logical_key text NOT NULL, result_ref text NOT NULL,
 PRIMARY KEY(space,consumer,logical_key,gen), FOREIGN KEY(space,consumer,eid) REFERENCES inbox
);
CREATE FUNCTION apply(s uuid,c text,e text,h bytea,status text,k text,r text,g bigint)
 RETURNS text LANGUAGE plpgsql AS $$
DECLARE seen inbox;
BEGIN
 INSERT INTO inbox VALUES(s,c,e,h,status) ON CONFLICT DO NOTHING;
 IF NOT FOUND THEN
  SELECT * INTO STRICT seen FROM inbox WHERE (space,consumer,eid)=(s,c,e);
  IF seen.event_sha<>h THEN RAISE EXCEPTION 'event conflict'; END IF;
  RETURN seen.outcome;
 END IF;
 IF status='applied' THEN
  INSERT INTO effect VALUES(s,c,e,g,k,r) ON CONFLICT DO NOTHING;
  IF NOT FOUND AND NOT EXISTS(SELECT FROM effect WHERE (space,consumer,logical_key,gen,result_ref)=(s,c,k,g,r))
  THEN RAISE EXCEPTION 'effect conflict'; END IF;
 END IF;
 RETURN status;
END $$;
CREATE VIEW latest_effect AS SELECT DISTINCT ON (space,consumer,logical_key) *
 FROM effect ORDER BY space,consumer,logical_key,gen DESC;
REVOKE ALL ON SCHEMA sink FROM PUBLIC;
COMMIT;

-- The local ban and its durable outbox are one row. Subject-specific labels
-- stay in the consumer database. Only the proof is sent to the library.
BEGIN;
SET LOCAL search_path=sink,pg_catalog;
CREATE TABLE feedback (
 space uuid, consumer text, command text, eid text NOT NULL, output_id text NOT NULL,
 evidence jsonb NOT NULL, corrected jsonb NOT NULL, proof bytea NOT NULL CHECK(octet_length(proof)=32),
 PRIMARY KEY(space,consumer,command), FOREIGN KEY(space,consumer,eid) REFERENCES inbox
);
CREATE TABLE revised (
 space uuid, consumer text, command text, version text NOT NULL, result jsonb NOT NULL,
 resolved_by text NOT NULL, PRIMARY KEY(space,consumer,command),
 FOREIGN KEY(space,consumer,command) REFERENCES feedback,
 FOREIGN KEY(space,consumer,resolved_by) REFERENCES inbox(space,consumer,eid)
);
CREATE VIEW pending_feedback AS
 SELECT f.* FROM feedback f LEFT JOIN revised r USING(space,consumer,command)
 WHERE r.version IS NULL;
COMMIT;
