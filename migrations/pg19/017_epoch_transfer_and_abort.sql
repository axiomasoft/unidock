-- Snapshot recovery follows 011: global gate -> snapshot -> jobs -> outbox.
-- A waiting transaction must see the latest committed revocation after taking the lock.
CREATE FUNCTION fs.abort_building_snapshot(
    p_epoch bigint, p_snap fs.ident, p_reason fs.ident
) RETURNS boolean
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, fs, pg_temp AS $$
DECLARE
    s fs.lib_snapshot;
    evidence fs.digest;
BEGIN
    PERFORM fs.gate_lock_global_exclusive();
    PERFORM fs.demand(current_setting('transaction_isolation') = 'read committed', 'isolation');
    PERFORM fs.guard(p_epoch);
    SELECT * INTO s FROM fs.lib_snapshot WHERE snap = p_snap FOR UPDATE;
    IF NOT FOUND OR s.state <> 'building' THEN
        RETURN false;
    END IF;
    PERFORM fs.demand(p_reason IS NOT NULL, 'missing reason');

    UPDATE fs.lib_snapshot
    SET state = 'failed', reason = p_reason, lifecycle_updated_at = clock_timestamp()
    WHERE snap = p_snap AND state = 'building';

    UPDATE fs.wrk_job
    SET state = 'failed', worker = NULL, expires = NULL, reason = p_reason
    WHERE snap = p_snap AND run IS NULL AND state NOT IN ('done', 'failed', 'cancelled');

    evidence := sha256(convert_to(
        jsonb_build_array('abort_building_snapshot', s.rev, p_snap, p_epoch, p_reason)::text, 'UTF8'
    ));
    INSERT INTO fs.lib_audit(actor, action, object_id, decision, epoch, proof)
    VALUES (current_user, 'abort_building_snapshot', p_snap, p_reason, p_epoch, evidence);
    -- A building snapshot has no run. Use the existing invalidation event (002).
    INSERT INTO fs.wrk_event(eid, rev, snap, kind, epoch, proof)
    VALUES (uuidv7()::text, s.rev, p_snap, 'quality.changed', p_epoch, evidence);
    RETURN true;
END $$;

CREATE FUNCTION fs.transfer_snapshot_epoch(
    p_epoch bigint, p_snap fs.ident
) RETURNS integer
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, fs, pg_temp AS $$
DECLARE
    s fs.lib_snapshot;
    updated integer;
BEGIN
    PERFORM fs.gate_lock_global_exclusive();
    PERFORM fs.demand(current_setting('transaction_isolation') = 'read committed', 'isolation');
    PERFORM fs.guard(p_epoch);
    SELECT * INTO s FROM fs.lib_snapshot WHERE snap = p_snap FOR UPDATE;
    IF NOT FOUND OR s.state <> 'building' OR NOT fs.path_ok(s.rev) THEN
        RETURN 0;
    END IF;

    -- The next claim advances the fence. Never reassign a potentially sent attempt.
    UPDATE fs.wrk_job AS j
    SET epoch = p_epoch,
        state = CASE WHEN j.state = 'leased' THEN 'ready' ELSE j.state END,
        worker = NULL,
        expires = NULL
    WHERE j.snap = p_snap AND j.run IS NULL AND j.state IN ('ready', 'leased') AND j.epoch < p_epoch
      AND NOT EXISTS (
          SELECT FROM fs.wrk_attempt AS a
          WHERE a.job = j.job AND a.transport NOT IN ('reserved', 'not_sent')
      );
    GET DIAGNOSTICS updated = ROW_COUNT;
    RETURN updated;
END $$;

REVOKE EXECUTE ON FUNCTION
    fs.abort_building_snapshot(bigint, fs.ident, fs.ident),
    fs.transfer_snapshot_epoch(bigint, fs.ident)
FROM PUBLIC;
GRANT EXECUTE ON FUNCTION
    fs.abort_building_snapshot(bigint, fs.ident, fs.ident),
    fs.transfer_snapshot_epoch(bigint, fs.ident)
TO fs_coordinator;
