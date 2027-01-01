-- First-pass document failures survive a coordinator restart. pending_read
-- still counts deferred work, but both drain selectors honour due_at.
CREATE TABLE fs.wrk_read_retry (
    rev fs.ident PRIMARY KEY REFERENCES fs.lib_revision,
    attempts integer NOT NULL CHECK (attempts BETWEEN 1 AND 5),
    reason fs.ident NOT NULL,
    fault_id fs.ident NOT NULL,
    due_at timestamptz NOT NULL
);

GRANT SELECT, INSERT, UPDATE ON fs.wrk_read_retry TO fs_coordinator;

CREATE FUNCTION fs.defer_read(p_rev fs.ident, p_reason fs.ident, p_reader fs.digest, p_id fs.ident)
RETURNS boolean
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, fs, pg_temp AS $$
DECLARE
    e bigint;
    n integer;
    target fs.ident;
    terminal fs.ident := CASE WHEN p_reason IN ('reader_failed', 'Corrupt', 'CursorConflict')
        THEN p_reason ELSE 'document_db_error' END;
BEGIN
    PERFORM fs.gate_lock_global_exclusive();
    PERFORM fs.demand(current_setting('transaction_isolation') = 'read committed', 'isolation');
    SELECT epoch INTO STRICT e FROM fs.lib_gate;
    PERFORM fs.guard(e);
    IF NOT EXISTS (SELECT FROM fs.pending_read WHERE rev = p_rev) THEN
        RETURN false;
    END IF;
    -- An exhausted reader with a live build already spent its in-process
    -- budget. Close it immediately, including when replaying a lost reply.
    IF terminal <> 'document_db_error' THEN
        FOR target IN
            SELECT snap FROM fs.lib_snapshot
            WHERE rev = p_rev AND state = 'building' ORDER BY snap FOR UPDATE
        LOOP
            PERFORM fs.demand(fs.abort_building_snapshot(e, target, terminal), 'close');
        END LOOP;
        IF FOUND THEN RETURN false; END IF;
    END IF;
    INSERT INTO fs.wrk_read_retry AS r (rev, attempts, reason, fault_id, due_at)
    VALUES (p_rev, 1, p_reason, p_id, clock_timestamp() + interval '5 seconds')
    ON CONFLICT (rev) DO UPDATE SET
        attempts = r.attempts + 1,
        reason = excluded.reason,
        fault_id = excluded.fault_id,
        due_at = clock_timestamp() + CASE r.attempts
            WHEN 1 THEN interval '15 seconds'
            WHEN 2 THEN interval '60 seconds'
            WHEN 3 THEN interval '300 seconds'
            ELSE interval '0 seconds'
        END
    WHERE r.due_at <= clock_timestamp() AND r.attempts < 5 AND r.fault_id <> p_id
    RETURNING attempts INTO n;
    IF n IS DISTINCT FROM 5 THEN
        RETURN true;
    END IF;

    -- The failure can precede start(). Keep the actual reader identity, never
    -- an arbitrary enabled handler. A failed build never becomes the head.
    FOR target IN
        SELECT snap FROM fs.lib_snapshot
        WHERE rev = p_rev AND state = 'building' ORDER BY snap FOR UPDATE
    LOOP
        PERFORM fs.demand(fs.abort_building_snapshot(e, target, terminal), 'close');
    END LOOP;
    IF NOT FOUND THEN
        INSERT INTO fs.lib_snapshot (snap, rev, reader, build_key, state, inventory)
        SELECT uuidv7()::text, p_rev, spec, sha256(convert_to('retry:' || p_rev, 'UTF8')),
               'building', 'unknown'
        FROM fs.lib_handler WHERE spec = p_reader AND status = 'enabled' AND kind = 'reader'
        RETURNING snap INTO STRICT target;
        PERFORM fs.demand(fs.abort_building_snapshot(e, target, terminal), 'close');
    END IF;
    RETURN false;
END $$;

REVOKE EXECUTE ON FUNCTION fs.defer_read(fs.ident, fs.ident, fs.digest, fs.ident) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION fs.defer_read(fs.ident, fs.ident, fs.digest, fs.ident) TO fs_coordinator;
