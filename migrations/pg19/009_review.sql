-- Amendments are append-only. A missing provenance row never grants training.
BEGIN;
SET LOCAL search_path=fs,pg_catalog,pg_temp;
CREATE TABLE amendment (
    issue ident PRIMARY KEY REFERENCES finding,
    job ident NOT NULL, item ident NOT NULL,
    observation jsonb NOT NULL CHECK(jsonb_typeof(observation)='object'),
    method digest NOT NULL REFERENCES handler,
    proposal jsonb NOT NULL, reason ident NOT NULL,
    submitted timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY(job,item) REFERENCES outcome
);
CREATE TABLE review_action (
    issue ident REFERENCES amendment, actor ident, command ident,
    action text NOT NULL CHECK(action IN ('checking','blocked','fixed','dismissed','withdrawn')),
    details jsonb NOT NULL, proof digest NOT NULL,
    recorded timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(actor,command,issue)
);
CREATE UNIQUE INDEX one_decision ON review_action(issue) WHERE action IN ('fixed','dismissed');
CREATE UNIQUE INDEX one_withdrawal ON review_action(issue) WHERE action='withdrawn';
-- Only a separate administrator may provision reviewers, family provenance
-- or scoped grants. Coordinator, ingress and the reader cannot do this.
CREATE TABLE reviewer (
    source ident, actor ident, PRIMARY KEY(source,actor)
);
CREATE TABLE provenance (
    sha digest PRIMARY KEY REFERENCES blob, family ident NOT NULL,
    cohort text NOT NULL CHECK(cohort IN ('synthetic','development','regression','evaluation','unknown')),
    proof digest NOT NULL
);
CREATE TABLE training_permission (
    grant_id ident PRIMARY KEY, issue ident REFERENCES amendment NOT NULL,
    purpose ident NOT NULL, source ident NOT NULL, processor ident NOT NULL,
    issuer ident NOT NULL, proof digest NOT NULL,
    expires timestamptz NOT NULL, granted timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE training_revocation (
    grant_id ident PRIMARY KEY REFERENCES training_permission, actor ident NOT NULL,
    proof digest NOT NULL, revoked timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE VIEW eligible_amendment AS
 SELECT t.issue,t.purpose,t.processor,t.source,t.grant_id,t.expires
 FROM training_permission t JOIN amendment a USING(issue) JOIN finding f USING(issue)
 JOIN review_action d ON d.issue=a.issue AND d.action='fixed'
 JOIN reviewer v ON (v.source,v.actor)=(t.source,d.actor)
 WHERE f.state='fixed' AND f.reporter<>d.actor
 AND f.kind IN ('reader','ocr','analysis','consumer')
 AND (f.kind<>'analysis' OR d.details->>'replacement' IS NULL)
 AND (f.kind<>'consumer' OR (t.purpose=t.source AND t.purpose<>'general'))
 AND NOT EXISTS(SELECT FROM training_revocation x WHERE x.grant_id=t.grant_id)
 AND NOT EXISTS(SELECT FROM review_action z WHERE z.issue=a.issue AND z.action='withdrawn')
 AND NOT EXISTS(
    SELECT FROM input i JOIN snapshot s USING(snap) JOIN revision r USING(rev)
    LEFT JOIN provenance p ON p.sha=r.sha
    WHERE i.job=a.job AND (p.sha IS NULL OR p.cohort NOT IN ('synthetic','development')
      OR NOT path_ok(r.rev) OR EXISTS(SELECT FROM provenance b WHERE b.family=p.family
         AND b.cohort NOT IN ('synthetic','development'))))
 AND t.expires>clock_timestamp();
GRANT SELECT,INSERT ON amendment,review_action TO fs_coordinator;
GRANT SELECT ON reviewer,eligible_amendment TO fs_coordinator;
COMMIT;
