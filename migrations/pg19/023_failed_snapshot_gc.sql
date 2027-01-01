-- Guard both state and block transitions. A client-set GUC alone grants no permission.
CREATE OR REPLACE FUNCTION fs.building() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    s ident;
    v_allow_gc boolean;
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'immutable';
    END IF;
    IF TG_TABLE_NAME = 'lib_snapshot' THEN
        IF TG_OP = 'INSERT' THEN
            PERFORM fs.demand(NEW.state = 'building', 'initial state');
            RETURN NEW;
        END IF;
        PERFORM fs.demand(
            (OLD.snap, OLD.rev, OLD.reader, OLD.build_key) = (NEW.snap, NEW.rev, NEW.reader, NEW.build_key),
            'sealed'
        );
        PERFORM fs.demand(OLD.manifest IS NULL OR NEW.manifest = OLD.manifest, 'immutable manifest');
        PERFORM fs.demand(
            OLD.inventory_proof IS NULL OR NEW.inventory_proof = OLD.inventory_proof,
            'immutable inventory proof'
        );
        PERFORM fs.demand(OLD.state <> 'pruned', 'snapshot pruned');
        IF NOT pg_has_role(current_user, 'fs_owner', 'USAGE') THEN
            PERFORM fs.demand(NEW.lifecycle_updated_at >= OLD.lifecycle_updated_at, 'backdated snapshot');
            PERFORM fs.demand(NEW.bytes_reclaimed = OLD.bytes_reclaimed, 'immutable reclaimed bytes');
        END IF;
        IF OLD.state = 'building' THEN
            PERFORM fs.demand(NEW.state IN ('building', 'sealed', 'failed'), 'bad snapshot transition');
            -- Both the interrupt and prepared abort paths used to inherit the
            -- age of the unfinished build. Never spend the grace period early.
            IF NEW.state = 'failed' THEN
                NEW.lifecycle_updated_at := clock_timestamp();
            END IF;
        ELSIF OLD.state = 'sealed' THEN
            PERFORM fs.demand(NEW.state IN ('sealed', 'superseded', 'quarantined'), 'bad snapshot transition');
        ELSIF OLD.state = 'failed' THEN
            IF NEW.retention_policy IS DISTINCT FROM OLD.retention_policy THEN
                NEW.lifecycle_updated_at := clock_timestamp();
            END IF;
            PERFORM fs.demand(NEW.state IN ('failed', 'quarantined', 'pruned'), 'bad snapshot transition');
        ELSIF OLD.state = 'superseded' THEN
            PERFORM fs.demand(NEW.state IN ('superseded', 'sealed', 'quarantined', 'pruned'), 'bad snapshot transition');
        ELSIF OLD.state = 'quarantined' THEN
            PERFORM fs.demand(NEW.state IN ('quarantined', 'pruned'), 'bad snapshot transition');
        END IF;
        IF NEW.state = 'pruned' THEN
            v_allow_gc := current_user = 'fs_owner' AND COALESCE(current_setting('unidock.allow_snapshot_gc', true), '') = 'on';
            PERFORM fs.demand(v_allow_gc, 'gc guard required');
        END IF;
        RETURN NEW;
    END IF;

    SELECT snap INTO s FROM fs.lib_snapshot WHERE snap = NEW.snap AND state = 'building' FOR SHARE;
    PERFORM fs.demand(FOUND, 'sealed');
    IF TG_OP = 'UPDATE' THEN
        PERFORM fs.demand(
            OLD.state = 'pending'
            AND (OLD.snap, OLD.part, OLD.ordinal, OLD.locator, OLD.acl)
              = (NEW.snap, NEW.part, NEW.ordinal, NEW.locator, NEW.acl),
            'part fixed'
        );
    ELSIF TG_TABLE_NAME IN ('lib_block', 'lib_anchor') THEN
        PERFORM fs.demand(
            EXISTS (SELECT FROM fs.lib_part WHERE snap = s AND part = NEW.part AND state = 'pending'),
            'part closed'
        );
    END IF;
    RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION fs.protect_lib_block_gc() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' AND current_user = 'fs_owner' AND COALESCE(current_setting('unidock.allow_snapshot_gc', true), '') = 'on' THEN
        RETURN OLD;
    END IF;
    RAISE EXCEPTION 'immutable lib_block';
END $$;


-- Old failures have no reliable failure time. Start a full grace window for
-- them at upgrade. Leave the creation time and all evidence untouched.
UPDATE fs.lib_snapshot SET lifecycle_updated_at = greatest(lifecycle_updated_at, statement_timestamp())
WHERE state = 'failed';

CREATE INDEX failed_snapshot_age ON fs.lib_snapshot (lifecycle_updated_at, snap)
WHERE state = 'failed' AND bytes_reclaimed = 0;

-- Both public entry points share exactly the same exclusion and lock policy.
CREATE FUNCTION fs.compact_snapshot_payloads(
    p_older_than interval, p_limit integer, p_dry_run boolean, p_failed boolean
)
RETURNS TABLE(
    snap ident,
    rev ident,
    prev_state text,
    blocks_deleted bigint,
    bytes_reclaimed bigint,
    dry_run boolean,
    action text
)
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, fs, pg_temp
AS $$
DECLARE
    v_source text;
    v_previous_gc text := COALESCE(current_setting('unidock.allow_snapshot_gc', true), 'off');
    v_epoch bigint;
    v_gate_retention text;
    v_cutoff timestamptz;
    v_rec record;
    v_blocks bigint;
    v_bytes bigint;
    v_proof digest;
BEGIN
    PERFORM fs.demand(current_setting('transaction_isolation') = 'read committed', 'isolation');
    PERFORM fs.demand(nullif(current_setting('unidock.tenant', true), '') IS NULL, 'filtered catalog');
    PERFORM fs.demand(p_dry_run IS NOT NULL AND p_failed IS NOT NULL, 'missing gc mode');
    -- Mirror the CLI's day-only window, including for direct SQL calls.
    PERFORM fs.demand(NOT p_failed OR (
        isfinite(p_older_than)
        AND extract(YEAR FROM p_older_than) = 0 AND extract(MONTH FROM p_older_than) = 0
        AND extract(DAY FROM p_older_than) BETWEEN 1 AND 36500
        AND extract(HOUR FROM p_older_than) = 0 AND extract(MINUTE FROM p_older_than) = 0
        AND extract(SECOND FROM p_older_than) = 0
    ), 'failed grace requires whole days');
    -- Block resync and new deliveries before taking the selection snapshot.
    PERFORM fs.gate_lock_global_exclusive();
    SELECT g.epoch, g.retention_policy
    INTO v_epoch, v_gate_retention
    FROM fs.lib_gate g
    WHERE g.singleton AND g.ready;
    PERFORM fs.demand(FOUND, 'gate closed');
    PERFORM fs.demand(p_older_than >= interval '0 seconds', 'negative grace window');
    PERFORM fs.demand(p_limit BETWEEN 1 AND 10000, 'invalid gc limit');

    v_cutoff := clock_timestamp() - p_older_than;

    PERFORM fs.demand(NOT p_failed OR v_cutoff < clock_timestamp(), 'invalid failed cutoff');
    FOR v_rec IN
        SELECT s.snap, s.rev, s.state, s.manifest, r.doc
        FROM fs.lib_snapshot s
        JOIN fs.lib_revision r ON r.rev = s.rev
        WHERE (
            (NOT p_failed AND s.state IN ('superseded', 'quarantined'))
            OR (p_failed AND s.state = 'failed' AND s.bytes_reclaimed = 0
                AND EXISTS (SELECT FROM fs.lib_block b WHERE b.snap = s.snap))
        )
          AND EXISTS (SELECT FROM fs.lib_acquisition a WHERE a.rev = r.rev)
          AND NOT EXISTS (
              SELECT FROM fs.lib_snapshot building
              WHERE building.rev = s.rev AND building.state = 'building'
          )
          AND NOT EXISTS (
              SELECT FROM fs.wrk_input wi JOIN fs.wrk_job j ON j.job = wi.job
              WHERE wi.snap = s.snap AND j.state IN ('ready', 'leased', 'waiting', 'reconcile')
          )
          AND s.lifecycle_updated_at <= v_cutoff
          AND (s.retention_policy = 'compact_superseded' OR v_gate_retention = 'compact_superseded')
          AND NOT EXISTS (SELECT 1 FROM fs.lib_head h WHERE h.snap = s.snap)
          AND s.pin_reason IS NULL
          AND NOT EXISTS (
              SELECT 1
              FROM (
                  SELECT DISTINCT ON (t.doc, t.rev, t.namespace, t.label, t.author)
                      t.present, t.label
                  FROM fs.lib_tag t
                  WHERE t.doc = r.doc
                    AND (t.rev IS NULL OR t.rev = s.rev)
                    AND t.label IN ('gold_verified', 'pin')
                  ORDER BY t.doc, t.rev, t.namespace, t.label, t.author, t.seq DESC
              ) latest_tags
              WHERE latest_tags.present = true
          )
          AND NOT EXISTS (
              SELECT 1
              FROM fs.lib_ir_overlay ov
              WHERE ov.snap = s.snap
                AND ov.layer = 'human_verified'
          )
          AND NOT EXISTS (
              SELECT 1
              FROM fs.pol_finding f
              WHERE (f.snap = s.snap OR f.replacement = s.snap)
                AND f.state IN ('open', 'checking', 'blocked')
          )
          -- PG19 delivery outbox is fs.wrk_delivery (hst_delivery in design docs).
          AND NOT EXISTS (
              SELECT 1
              FROM fs.wrk_event ev
              JOIN fs.wrk_delivery d ON d.eid = ev.eid
              WHERE ev.snap = s.snap
                AND d.ack IS NULL
          )
          AND NOT EXISTS (
              SELECT 1
              FROM fs.wrk_job j
              WHERE j.snap = s.snap
                AND j.state IN ('ready', 'leased', 'waiting', 'reconcile')
          )
          AND NOT EXISTS (
              SELECT 1
              FROM fs.wrk_run wr
              WHERE wr.snap = s.snap
                AND wr.state IN ('planning', 'active', 'paused')
          )
          AND NOT EXISTS (
              SELECT 1
              FROM fs.rev_training_permission tp
              JOIN fs.rev_amendment ra ON ra.issue = tp.issue
              WHERE tp.expires > clock_timestamp()
                AND NOT EXISTS (
                    SELECT 1 FROM fs.rev_training_revocation tr WHERE tr.grant_id = tp.grant_id
                )
                AND (
                    EXISTS (
                        SELECT 1 FROM fs.wrk_input wi
                        WHERE wi.job = ra.job AND wi.snap = s.snap
                    )
                    OR EXISTS (
                        SELECT 1 FROM fs.pol_finding pf
                        WHERE pf.issue = ra.issue AND (pf.snap = s.snap OR pf.replacement = s.snap)
                    )
                )
          )
        ORDER BY s.lifecycle_updated_at ASC, s.snap ASC
        LIMIT p_limit
        FOR UPDATE OF s SKIP LOCKED
    LOOP
        -- A revision can have several receipts. Use every receive_bound key.
        FOR v_source IN
            SELECT DISTINCT a.source FROM fs.lib_acquisition a
            WHERE a.rev = v_rec.rev ORDER BY a.source
        LOOP
            PERFORM fs.gate_lock_doc_exclusive(v_source, v_rec.doc);
        END LOOP;

        SELECT count(*)::bigint, COALESCE(sum(octet_length(b.body)), 0)::bigint
        INTO v_blocks, v_bytes
        FROM fs.lib_block b
        WHERE b.snap = v_rec.snap;

        snap := v_rec.snap;
        rev := v_rec.rev;
        prev_state := v_rec.state;
        blocks_deleted := v_blocks;
        bytes_reclaimed := v_bytes;
        dry_run := p_dry_run;
        IF p_dry_run THEN
            action := CASE WHEN p_failed THEN 'would_compact_failed' ELSE 'would_prune' END;
        ELSE
            -- Restore the prior setting even when the caller supplied a local value.
            PERFORM set_config('unidock.allow_snapshot_gc', 'on', true);
            DELETE FROM fs.lib_block b WHERE b.snap = v_rec.snap;
            IF p_failed THEN
                UPDATE fs.lib_snapshot ls
                SET bytes_reclaimed = ls.bytes_reclaimed + v_bytes,
                    lifecycle_updated_at = clock_timestamp()
                WHERE ls.snap = v_rec.snap;
                action := 'compacted_failed';
            ELSE
                UPDATE fs.lib_snapshot ls
                SET state = 'pruned',
                    pruned_at = clock_timestamp(),
                    pruned_reason = 'compact_superseded',
                    bytes_reclaimed = ls.bytes_reclaimed + v_bytes,
                    lifecycle_updated_at = clock_timestamp()
                WHERE ls.snap = v_rec.snap;
                action := 'pruned';
            END IF;
            PERFORM set_config('unidock.allow_snapshot_gc', v_previous_gc, true);
            v_proof := COALESCE(v_rec.manifest, sha256(convert_to(v_rec.snap, 'UTF8')));
            INSERT INTO fs.lib_audit(actor, action, object_id, decision, epoch, proof)
            VALUES ('snapshot_gc',
                CASE WHEN p_failed THEN 'compact_failed_snapshot' ELSE 'compact_superseded_snapshot' END,
                v_rec.snap, action, v_epoch, v_proof);
        END IF;
        RETURN NEXT;
    END LOOP;
END $$;
REVOKE EXECUTE ON FUNCTION fs.compact_snapshot_payloads(interval, integer, boolean, boolean)
FROM PUBLIC, fs_coordinator;

CREATE OR REPLACE FUNCTION fs.compact_superseded_snapshots(
    p_older_than interval DEFAULT interval '30 days',
    p_limit integer DEFAULT 100,
    p_dry_run boolean DEFAULT true
)
RETURNS TABLE(
    snap ident,
    rev ident,
    prev_state text,
    blocks_deleted bigint,
    bytes_reclaimed bigint,
    dry_run boolean,
    action text
)
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, fs, pg_temp AS $$
    SELECT * FROM fs.compact_snapshot_payloads($1, $2, $3, false)
$$;
REVOKE EXECUTE ON FUNCTION fs.compact_superseded_snapshots(interval, integer, boolean) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION fs.compact_superseded_snapshots(interval, integer, boolean) TO fs_coordinator;

CREATE OR REPLACE FUNCTION fs.compact_failed_snapshots(
    p_older_than interval,
    p_limit integer DEFAULT 100,
    p_dry_run boolean DEFAULT true
)
RETURNS TABLE(
    snap ident,
    rev ident,
    prev_state text,
    blocks_deleted bigint,
    bytes_reclaimed bigint,
    dry_run boolean,
    action text
)
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, fs, pg_temp AS $$
    SELECT * FROM fs.compact_snapshot_payloads($1, $2, $3, true)
$$;
REVOKE EXECUTE ON FUNCTION fs.compact_failed_snapshots(interval, integer, boolean) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION fs.compact_failed_snapshots(interval, integer, boolean) TO fs_coordinator;

CREATE OR REPLACE VIEW fs.v_storage_bloat_summary WITH (security_invoker = true) AS
SELECT
    (SELECT g.retention_policy FROM fs.lib_gate g WHERE g.singleton) AS retention_policy,
    (SELECT count(*)::bigint FROM fs.lib_snapshot s JOIN fs.lib_head h ON h.snap = s.snap) AS active_head_snapshots,
    (SELECT count(*)::bigint FROM fs.lib_snapshot s WHERE s.state = 'sealed' AND NOT EXISTS (SELECT 1 FROM fs.lib_head h WHERE h.snap = s.snap)) AS sealed_non_head_snapshots,
    (SELECT count(*)::bigint FROM fs.lib_snapshot s WHERE s.state = 'superseded') AS superseded_snapshots,
    (SELECT count(*)::bigint FROM fs.lib_snapshot s WHERE s.state = 'quarantined') AS quarantined_snapshots,
    (SELECT count(*)::bigint FROM fs.lib_snapshot s WHERE s.state = 'pruned') AS pruned_snapshots,
    (SELECT count(*)::bigint FROM fs.lib_snapshot s WHERE s.state = 'failed') AS failed_snapshots,
    (SELECT count(*)::bigint FROM fs.lib_snapshot s WHERE s.state = 'building') AS building_snapshots,
    (SELECT count(*)::bigint FROM fs.lib_block b JOIN fs.lib_head h ON h.snap = b.snap) AS active_head_blocks,
    (SELECT COALESCE(sum(octet_length(b.body)), 0)::bigint FROM fs.lib_block b JOIN fs.lib_head h ON h.snap = b.snap) AS active_head_bytes,
    (SELECT count(*)::bigint FROM fs.lib_block b JOIN fs.lib_snapshot s ON s.snap = b.snap WHERE s.state IN ('superseded', 'quarantined')) AS reclaimable_blocks,
    (SELECT COALESCE(sum(octet_length(b.body)), 0)::bigint FROM fs.lib_block b JOIN fs.lib_snapshot s ON s.snap = b.snap WHERE s.state IN ('superseded', 'quarantined')) AS reclaimable_bytes,
    (SELECT COALESCE(sum(s.bytes_reclaimed), 0)::bigint FROM fs.lib_snapshot s) AS total_bytes_reclaimed,
    pg_table_size('fs.lib_block'::regclass)::bigint AS lib_block_table_bytes,
    pg_indexes_size('fs.lib_block'::regclass)::bigint AS lib_block_index_bytes,
    (SELECT count(*)::bigint FROM fs.wrk_job) AS wrk_job_rows,
    pg_total_relation_size('fs.wrk_job'::regclass)::bigint AS wrk_job_total_bytes,
    (SELECT count(*)::bigint FROM fs.wrk_attempt) AS wrk_attempt_rows,
    pg_total_relation_size('fs.wrk_attempt'::regclass)::bigint AS wrk_attempt_total_bytes,
    (SELECT count(*)::bigint FROM fs.wrk_delivery) AS wrk_delivery_rows,
    (SELECT count(*)::bigint FROM fs.wrk_delivery WHERE ack IS NULL) AS wrk_delivery_unacked_rows,
    pg_total_relation_size('fs.wrk_delivery'::regclass)::bigint AS wrk_delivery_total_bytes;
