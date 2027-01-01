-- A request allocates a fresh immutable identity. Retain the former head for
-- compare-and-swap and the last budget for diagnosis across a manual retry.
CREATE TABLE fs.wrk_rebuild (
    ticket fs.digest NOT NULL,
    selection_sha fs.digest NOT NULL,
    rev fs.ident NOT NULL,
    snap fs.ident NOT NULL UNIQUE,
    origin fs.ident NOT NULL,
    previous fs.ident,
    prior_attempts integer NOT NULL,
    prior_reason fs.ident,
    PRIMARY KEY (ticket, rev),
    FOREIGN KEY (snap, rev) REFERENCES fs.lib_snapshot (snap, rev),
    FOREIGN KEY (origin, rev) REFERENCES fs.lib_snapshot (snap, rev),
    CHECK (previous IS NULL OR previous = origin)
);

CREATE INDEX rebuild_revision ON fs.wrk_rebuild (rev);
GRANT SELECT ON fs.wrk_rebuild TO fs_coordinator;

CREATE FUNCTION fs.request_rebuild(
    p_epoch bigint, p_old fs.ident, p_reader fs.digest, p_ticket fs.digest, p_selection_sha fs.digest
) RETURNS fs.ident
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, fs, pg_temp AS $$
DECLARE
    r fs.ident;
    former fs.ident;
    target fs.ident := uuidv7()::text;
    budget fs.wrk_read_retry;
BEGIN
    PERFORM fs.gate_lock_global_exclusive();
    PERFORM fs.demand(current_setting('transaction_isolation') = 'read committed', 'isolation');
    PERFORM fs.guard(p_epoch);
    SELECT s.rev, h.snap INTO STRICT r, former
    FROM fs.lib_snapshot AS s
    JOIN fs.lib_revision AS v USING (rev)
    LEFT JOIN fs.lib_head AS h USING (rev)
    WHERE s.snap = p_old AND fs.path_ok(s.rev)
        AND EXISTS (SELECT FROM fs.lib_replica AS u WHERE u.sha = v.sha AND u.state = 'held')
        AND NOT EXISTS (SELECT FROM fs.lib_snapshot AS b WHERE b.rev = s.rev AND b.state = 'building')
        AND ((s.state = 'sealed' AND h.snap = s.snap AND fs.readable(s.snap))
            OR (s.state = 'failed' AND h.snap IS NULL AND s.snap = (
                SELECT f.snap FROM fs.lib_snapshot AS f WHERE f.rev = s.rev
                ORDER BY f.created_at DESC, f.snap DESC LIMIT 1
            )))
    FOR UPDATE OF s;
    PERFORM FROM fs.lib_handler WHERE spec = p_reader AND status = 'enabled' AND kind = 'reader' FOR SHARE;
    PERFORM fs.demand(FOUND, 'reader unavailable');
    INSERT INTO fs.lib_snapshot (snap, rev, reader, build_key, state, inventory)
    VALUES (target, r, p_reader,
        sha256(convert_to(jsonb_build_array('rebuild', p_old, encode(p_ticket, 'hex'))::text, 'UTF8')),
        'building', 'unknown');
    DELETE FROM fs.wrk_read_retry WHERE rev = r RETURNING * INTO budget;
    INSERT INTO fs.wrk_rebuild (ticket, selection_sha, rev, snap, origin, previous, prior_attempts, prior_reason)
    VALUES (p_ticket, p_selection_sha, r, target, p_old, former, coalesce(budget.attempts, 0), budget.reason);
    INSERT INTO fs.lib_audit (actor, action, object_id, decision, epoch, proof)
    VALUES (session_user, 'rebuild', target, 'queued', p_epoch, p_ticket);
    RETURN target;
END $$;

REVOKE EXECUTE ON FUNCTION fs.request_rebuild(bigint, fs.ident, fs.digest, fs.digest, fs.digest) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION fs.request_rebuild(bigint, fs.ident, fs.digest, fs.digest, fs.digest) TO fs_coordinator;

-- First reads have no terminal snapshot. Explicit replacements always do.
CREATE OR REPLACE VIEW fs.pending_read WITH (security_invoker = true) AS
WITH unfinished AS MATERIALIZED (
    SELECT a.rev, min(a.received_at) AS received_at
    FROM fs.lib_acquisition AS a
    WHERE NOT EXISTS (
        SELECT FROM fs.lib_snapshot AS s
        WHERE s.rev = a.rev AND s.state <> 'building'
    )
    GROUP BY a.rev
)
SELECT rev, received_at
FROM unfinished
WHERE fs.path_ok(rev)
UNION ALL
SELECT b.rev, s.created_at AS received_at
FROM fs.wrk_rebuild AS b
INNER JOIN fs.lib_snapshot AS s USING (snap, rev)
WHERE s.state = 'building' AND fs.path_ok(b.rev);
