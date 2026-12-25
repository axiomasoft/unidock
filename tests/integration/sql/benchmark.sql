-- P03.1. Необязательная схема на отдельном испытательном стенде с fs. Зависит от 01, 02.
BEGIN;
CREATE SCHEMA bench;
REVOKE ALL ON SCHEMA bench FROM PUBLIC;
CREATE ROLE fs_evaluator NOLOGIN;
GRANT USAGE ON SCHEMA bench,fs TO fs_evaluator;
-- Для малых сравнений проще фиксировать два неизменяемых массива отпечатков.
CREATE FUNCTION bench.valid_set(a fs.digest[]) RETURNS boolean LANGUAGE sql IMMUTABLE STRICT AS $$
 SELECT array_ndims(a)=1 AND array_lower(a,1)=1 AND cardinality(a)>0
    AND cardinality(a)=(SELECT count(DISTINCT h) FROM unnest(a) h)
$$;
CREATE TABLE bench.study(
 study fs.digest PRIMARY KEY, sources fs.digest[] NOT NULL CHECK(bench.valid_set(sources)),
 routes fs.digest[] NOT NULL CHECK(bench.valid_set(routes)), reps int NOT NULL CHECK(reps>0),
 protocol fs.digest NOT NULL, cohort fs.ident NOT NULL, created timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE bench.result(
 study fs.digest REFERENCES bench.study, source fs.digest, route fs.digest, rep int,
 status text NOT NULL CHECK(status IN ('ok','partial','denied','unsupported','timeout','unknown','invalid','failed','revoked')),
 run fs.ident UNIQUE REFERENCES fs.wrk_run, trace fs.digest NOT NULL, answer fs.digest, identity fs.digest,
 PRIMARY KEY(study,source,route,rep),
 CHECK(status<>'ok' OR identity IS NOT NULL),
 CHECK(status NOT IN ('ok','partial') OR (answer IS NOT NULL AND run IS NOT NULL))
);
CREATE FUNCTION bench.guard_slot() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog AS $$
BEGIN
 IF NOT EXISTS(SELECT FROM bench.study s WHERE s.study=NEW.study AND NEW.source=ANY(s.sources)
     AND NEW.route=ANY(s.routes) AND NEW.rep BETWEEN 1 AND s.reps)
 THEN RAISE EXCEPTION 'unexpected trial'; END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER guard_slot BEFORE INSERT ON bench.result FOR EACH ROW EXECUTE FUNCTION bench.guard_slot();
CREATE TABLE bench.score(
 study fs.digest, source fs.digest, route fs.digest, rep int,
 scoring fs.digest, gold fs.digest NOT NULL, verdict text NOT NULL CHECK(verdict IN
  ('exact','loss','unsafe','unscorable')), details fs.digest NOT NULL,
 PRIMARY KEY(study,source,route,rep,scoring),
 FOREIGN KEY(study,source,route,rep) REFERENCES bench.result
);
CREATE INDEX study_scored ON bench.score(study,scoring,route,verdict);
CREATE FUNCTION bench.immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'immutable benchmark'; END $$;
CREATE TRIGGER immutable BEFORE UPDATE OR DELETE ON bench.study FOR EACH ROW EXECUTE FUNCTION bench.immutable();
CREATE TRIGGER immutable BEFORE UPDATE OR DELETE ON bench.result FOR EACH ROW EXECUTE FUNCTION bench.immutable();
CREATE TRIGGER immutable BEFORE UPDATE OR DELETE ON bench.score FOR EACH ROW EXECUTE FUNCTION bench.immutable();
CREATE VIEW bench.matrix AS
 SELECT s.study,c.source,p.route,n.rep,coalesce(r.status,'pending') status,r.run,r.trace,r.answer,r.identity
 FROM bench.study s CROSS JOIN LATERAL unnest(s.sources) c(source)
 CROSS JOIN LATERAL unnest(s.routes) p(route) CROSS JOIN LATERAL generate_series(1,s.reps) n(rep)
 LEFT JOIN bench.result r ON (r.study,r.source,r.route,r.rep)=(s.study,c.source,p.route,n.rep);
REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA bench FROM PUBLIC;
GRANT EXECUTE ON FUNCTION bench.valid_set(fs.digest[]) TO fs_evaluator;
GRANT SELECT,INSERT ON bench.study,bench.result,bench.score TO fs_evaluator;
GRANT SELECT ON bench.matrix TO fs_evaluator;
COMMIT;
