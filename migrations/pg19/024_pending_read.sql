-- The installer takes its advisory lock before the DDL. Backfill must
-- see all prior commits after trigger installation has locked out writers.
SELECT fs.demand(
    current_setting('transaction_isolation') IN ('read committed', 'read uncommitted'),
    'first read backfill requires read committed'
);
SELECT fs.demand(nullif(current_setting('unidock.tenant', true), '') IS NULL, 'unscoped migration required');

-- Only active first reads need a marker. Receipt times and source visibility
-- still come from the caller's RLS-filtered acquisitions.
CREATE TABLE fs.wrk_first_read (
    rev fs.ident PRIMARY KEY REFERENCES fs.lib_revision (rev)
);
ALTER TABLE fs.wrk_first_read ENABLE ROW LEVEL SECURITY;
ALTER TABLE fs.wrk_first_read FORCE ROW LEVEL SECURITY;
CREATE POLICY maintain_first_read ON fs.wrk_first_read TO fs_owner
USING (true) WITH CHECK (true);
CREATE POLICY visible_first_read ON fs.wrk_first_read FOR SELECT TO fs_coordinator
USING (
    fs.path_ok(rev)
    AND (SELECT 1 FROM fs.lib_acquisition AS a WHERE a.rev = wrk_first_read.rev ORDER BY a.rev LIMIT 1) = 1
);
GRANT SELECT ON fs.wrk_first_read TO fs_coordinator;

-- Serialize re-delivery and completion per revision. NO KEY UPDATE is
-- compatible with the FK key-share locks. The statement after the wait
-- must see the latest commit, so reject fixed transaction snapshots.
CREATE FUNCTION fs.sync_first_read() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, fs, pg_temp AS $$
BEGIN
    PERFORM fs.demand(current_setting('transaction_isolation') IN ('read committed', 'read uncommitted'),
                      'first read requires read committed');
    PERFORM FROM fs.lib_revision WHERE rev = NEW.rev FOR NO KEY UPDATE;
    IF TG_TABLE_NAME = 'lib_acquisition' THEN
        IF NOT EXISTS (SELECT FROM fs.lib_snapshot WHERE rev = NEW.rev AND state <> 'building')
           AND fs.path_ok(NEW.rev) THEN
            INSERT INTO fs.wrk_first_read (rev) VALUES (NEW.rev) ON CONFLICT DO NOTHING;
        END IF;
    ELSE
        DELETE FROM fs.wrk_first_read WHERE rev = NEW.rev;
    END IF;
    RETURN NEW;
END $$;
REVOKE EXECUTE ON FUNCTION fs.sync_first_read() FROM PUBLIC;

CREATE TRIGGER first_receipt AFTER INSERT ON fs.lib_acquisition
FOR EACH ROW EXECUTE FUNCTION fs.sync_first_read();
CREATE TRIGGER finish_first_read AFTER UPDATE ON fs.lib_snapshot
FOR EACH ROW WHEN (OLD.state = 'building' AND NEW.state <> 'building')
EXECUTE FUNCTION fs.sync_first_read();

-- Revocation and blocking are permanent and may affect descendants.
-- Sweep only active work, once per statement. Always recheck at read time.
CREATE FUNCTION fs.prune_first_reads() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, fs, pg_temp AS $$
BEGIN
    DELETE FROM fs.wrk_first_read AS q WHERE NOT fs.path_ok(q.rev);
    RETURN NULL;
END $$;
REVOKE EXECUTE ON FUNCTION fs.prune_first_reads() FROM PUBLIC;
CREATE TRIGGER prune_reads AFTER UPDATE OF revoked ON fs.lib_revision
FOR EACH STATEMENT EXECUTE FUNCTION fs.prune_first_reads();
CREATE TRIGGER prune_reads AFTER UPDATE OF revoked ON fs.lib_document
FOR EACH STATEMENT EXECUTE FUNCTION fs.prune_first_reads();
CREATE TRIGGER prune_reads AFTER UPDATE OF blocked ON fs.lib_blob
FOR EACH STATEMENT EXECUTE FUNCTION fs.prune_first_reads();

-- A rebuild already has a terminal snapshot, so exclude it from the backfill.
INSERT INTO fs.wrk_first_read (rev)
SELECT p.rev FROM fs.pending_read AS p
WHERE NOT EXISTS (
    SELECT FROM fs.lib_snapshot AS s WHERE s.rev = p.rev AND s.state <> 'building'
);

CREATE INDEX snapshot_building ON fs.lib_snapshot (rev, snap) INCLUDE (created_at)
WHERE state = 'building';

-- Correlated scalar probes avoid materializing historical receipt sets
-- when the active queue is empty, including in tenant-scoped sessions.
CREATE OR REPLACE VIEW fs.pending_read WITH (security_invoker = true) AS
SELECT q.rev, r.received_at
FROM fs.wrk_first_read AS q
CROSS JOIN LATERAL (
    SELECT min(a.received_at) AS received_at FROM fs.lib_acquisition AS a WHERE a.rev = q.rev
) AS r
WHERE r.received_at IS NOT NULL AND fs.path_ok(q.rev)
    AND (SELECT 1 FROM fs.lib_snapshot AS t WHERE t.rev = q.rev AND t.state <> 'building' ORDER BY t.rev LIMIT 1) IS NULL
UNION ALL
SELECT s.rev, s.created_at AS received_at
FROM fs.lib_snapshot AS s
WHERE s.state = 'building' AND fs.path_ok(s.rev)
    AND (SELECT 1 FROM fs.wrk_rebuild AS b WHERE b.snap = s.snap AND b.rev = s.rev ORDER BY b.rev LIMIT 1) = 1
    AND (SELECT 1 FROM fs.lib_acquisition AS a WHERE a.rev = s.rev ORDER BY a.rev LIMIT 1) = 1;
