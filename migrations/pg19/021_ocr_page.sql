-- Optional trial output. The anchor selects an existing immutable PDF record;
-- this relation does not participate in lib_part, sealing or head promotion.
CREATE TABLE fs.lib_ocr_page (
    snap fs.ident,
    ref fs.ident,
    method fs.digest,
    epoch bigint NOT NULL CHECK (epoch > 0),
    attempt bigint NOT NULL CHECK (attempt > 0),
    state text NOT NULL,
    reason fs.ident,
    reply bytea,
    proof fs.digest GENERATED ALWAYS AS (sha256(reply)) STORED,
    PRIMARY KEY (snap, ref, method),
    FOREIGN KEY (snap, ref) REFERENCES fs.lib_anchor (snap, ref),
    CHECK (
        (state = 'pending' AND reason IS NULL AND reply IS NULL)
        OR (state = 'unavailable' AND reason IS NOT NULL AND reply IS NULL
            AND reason IN ('ocr_unavailable', 'ocr_budget', 'render_failed'))
        OR (state = 'done' AND reason IS NOT NULL AND reply IS NOT NULL
            AND reason IN ('ocr_unverified', 'empty_render', 'ocr_empty')
            AND octet_length(reply) BETWEEN 1 AND 33554432)
    )
);
ALTER TABLE fs.lib_ocr_page ALTER COLUMN reply SET STORAGE EXTERNAL;

-- Never expose derivatives of an unreadable or revoked snapshot.
ALTER TABLE fs.lib_ocr_page ENABLE ROW LEVEL SECURITY;
CREATE POLICY ocr_access ON fs.lib_ocr_page FOR SELECT TO fs_coordinator
    USING (EXISTS (
        SELECT FROM fs.lib_snapshot AS s
        JOIN fs.host_refs AS x USING (rev)
        CROSS JOIN fs.lib_gate AS g
        WHERE s.snap = lib_ocr_page.snap AND g.ready AND s.state IN ('sealed', 'superseded')
            AND fs.path_ok(s.rev) AND fs.readable(s.snap)
            AND NOT EXISTS (SELECT FROM fs.lib_part AS p WHERE p.snap = s.snap AND p.acl <> 'acl')
    ));
GRANT SELECT ON fs.lib_ocr_page TO fs_coordinator;

-- Serialize the per-method storage budget with the snapshot row lock.
-- This private helper runs only inside the two short writer transactions.
CREATE FUNCTION fs.lock_ocr_page(p_epoch bigint, p_snap fs.ident, p_ref fs.ident)
RETURNS void
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, fs, pg_temp AS $$
BEGIN
    PERFORM fs.demand(current_setting('transaction_isolation') = 'read committed', 'isolation');
    PERFORM fs.guard(p_epoch);
    PERFORM FROM fs.lib_snapshot AS s
    JOIN fs.host_refs AS x USING (rev)
    JOIN fs.lib_part AS p USING (snap)
    JOIN fs.lib_anchor AS a USING (snap, part)
    WHERE s.snap = p_snap AND a.ref = p_ref AND s.state IN ('sealed', 'superseded')
        AND fs.path_ok(s.rev) AND fs.readable(s.snap)
        AND NOT EXISTS (SELECT FROM fs.lib_part AS z WHERE z.snap = s.snap AND z.acl <> 'acl')
        AND p.locator ->> 'format' = 'pdf' AND p.reason = 'pdf_structure_only'
        AND a.ref = p.part || '-row1'
    FOR UPDATE OF s;
    PERFORM fs.demand(FOUND, 'denied');
END $$;

CREATE FUNCTION fs.begin_ocr_page(p_epoch bigint, p_snap fs.ident, p_ref fs.ident, p_method fs.digest)
RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, fs, pg_temp AS $$
DECLARE
    n bigint;
BEGIN
    PERFORM fs.lock_ocr_page(p_epoch, p_snap, p_ref);
    INSERT INTO fs.lib_ocr_page AS o (snap, ref, method, epoch, attempt, state)
    VALUES (p_snap, p_ref, p_method, p_epoch, 1, 'pending')
    ON CONFLICT (snap, ref, method) DO UPDATE
    SET state = 'pending', reason = NULL, epoch = p_epoch, attempt = o.attempt + 1
    WHERE o.state <> 'done'
    RETURNING attempt INTO n;
    RETURN n;
END $$;

CREATE FUNCTION fs.finish_ocr_page(
    p_epoch bigint, p_snap fs.ident, p_ref fs.ident, p_method fs.digest,
    p_attempt bigint, p_reason fs.ident, p_reply bytea
) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, fs, pg_temp AS $$
BEGIN
    PERFORM fs.lock_ocr_page(p_epoch, p_snap, p_ref);
    IF p_reply IS NOT NULL AND octet_length(p_reply) + (
        SELECT coalesce(sum(octet_length(reply)), 0) FROM fs.lib_ocr_page
        WHERE snap = p_snap AND method = p_method
    ) > 268435456 THEN
        p_reason := 'ocr_budget';
        p_reply := NULL;
    END IF;
    UPDATE fs.lib_ocr_page
    SET state = CASE WHEN p_reply IS NULL THEN 'unavailable' ELSE 'done' END,
        reason = p_reason, reply = p_reply
    WHERE snap = p_snap AND ref = p_ref AND method = p_method
        AND epoch = p_epoch AND attempt = p_attempt AND state = 'pending';
    RETURN FOUND;
END $$;

REVOKE EXECUTE ON FUNCTION fs.lock_ocr_page(bigint, fs.ident, fs.ident) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION fs.begin_ocr_page(bigint, fs.ident, fs.ident, fs.digest),
    fs.finish_ocr_page(bigint, fs.ident, fs.ident, fs.digest, bigint, fs.ident, bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION fs.begin_ocr_page(bigint, fs.ident, fs.ident, fs.digest),
    fs.finish_ocr_page(bigint, fs.ident, fs.ident, fs.digest, bigint, fs.ident, bytea) TO fs_coordinator;
