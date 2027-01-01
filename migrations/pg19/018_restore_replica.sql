-- A custom GUC alone is writable by the coordinator. Only the definer of
-- restore_replica runs the update as fs_owner, with a transaction-local setting.
CREATE OR REPLACE FUNCTION fs.check_retirement() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, fs, pg_temp AS $$
BEGIN
    PERFORM fs.demand(
        (OLD.state, NEW.state) IN (('held', 'lost'), ('held', 'retiring'), ('retiring', 'removed'))
        OR ((OLD.state, NEW.state) = ('lost', 'held')
            AND current_user = 'fs_owner'
            AND current_setting('fs.restore_replica', true) = 'on'),
        'replica transition'
    );
    IF NEW.state IN ('retiring', 'removed') THEN
        PERFORM fs.demand(NEW.kind = 'managed' AND EXISTS (
            SELECT FROM fs.pol_retirement AS t
            WHERE (t.store, t.object_id, t.ver) = (NEW.store, NEW.object_id, NEW.ver)
              AND ((NEW.state = 'retiring' AND OLD.state = 'held' AND t.completed IS NULL)
                OR (NEW.state = 'removed' AND OLD.state = 'retiring' AND t.completed IS NOT NULL))
        ), 'ticket required');
    END IF;
    RETURN NEW;
END $$;

CREATE FUNCTION fs.restore_replica(
    p_epoch bigint, p_space uuid, p_object fs.ident, p_sha fs.digest, p_bytes bigint
) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, fs, pg_temp
AS $$
DECLARE
    r fs.lib_replica;
BEGIN
    PERFORM fs.gate_lock_global_exclusive();
    PERFORM fs.demand(current_setting('transaction_isolation') = 'read committed', 'isolation');
    PERFORM fs.guard(p_epoch);
    PERFORM fs.demand(EXISTS (SELECT FROM fs.lib_gate WHERE space = p_space), 'wrong volume');
    -- The file name must identify a single immutable replica, across versions and stores.
    SELECT * INTO STRICT r FROM fs.lib_replica WHERE object_id = p_object FOR UPDATE;
    PERFORM fs.demand(r.sha = p_sha AND EXISTS (
        SELECT FROM fs.lib_blob WHERE sha = r.sha AND bytes = p_bytes
    ), 'replica mismatch');
    IF r.state <> 'lost' THEN
        RETURN false;
    END IF;

    PERFORM set_config('fs.restore_replica', 'on', true);
    UPDATE fs.lib_replica SET state = 'held'
    WHERE (store, object_id, ver) = (r.store, r.object_id, r.ver) AND state = 'lost';
    PERFORM fs.demand(FOUND, 'replica transition');
    PERFORM set_config('fs.restore_replica', 'off', true);

    INSERT INTO fs.lib_audit(actor, action, object_id, decision, epoch, proof)
    VALUES (session_user, 'restore_replica', p_object, 'held', p_epoch, p_sha);
    RETURN true;
END $$;

REVOKE EXECUTE ON FUNCTION fs.restore_replica(bigint, uuid, fs.ident, fs.digest, bigint) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION fs.restore_replica(bigint, uuid, fs.ident, fs.digest, bigint) TO fs_coordinator;
