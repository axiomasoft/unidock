-- Domain lib_/wrk_/pol_/rev_: snapshot lifecycle states, fail-closed D13 GC compaction,
-- advisory-lock-guarded pruning, and bloat observability view.
-- Append-only migration; published 001..015 remain immutable.
-- Note: PG19 event delivery outbox table is fs.wrk_delivery (referred to as hst_delivery in T25 docs).

ALTER TABLE fs.lib_gate
    ADD COLUMN retention_policy text NOT NULL DEFAULT 'keep'
        CHECK (retention_policy IN ('keep', 'compact_superseded'));

ALTER TABLE fs.lib_snapshot
    ADD COLUMN created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    ADD COLUMN lifecycle_updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    ADD COLUMN superseded_by ident REFERENCES fs.lib_snapshot(snap),
    ADD COLUMN pruned_at timestamptz,
    ADD COLUMN pruned_reason ident,
    ADD COLUMN pin_reason ident,
    ADD COLUMN retention_policy text NOT NULL DEFAULT 'keep'
        CHECK (retention_policy IN ('keep', 'compact_superseded')),
    ADD COLUMN bytes_reclaimed bigint NOT NULL DEFAULT 0
        CHECK (bytes_reclaimed >= 0);

-- Replace legacy lib_snapshot CHECK constraints on state/manifest/inventory.
DO $$
DECLARE
    r record;
BEGIN
    FOR r IN
        SELECT conname
        FROM pg_catalog.pg_constraint
        WHERE conrelid = 'fs.lib_snapshot'::regclass
          AND contype = 'c'
          AND (
              pg_get_constraintdef(oid) LIKE '%state%'
              OR pg_get_constraintdef(oid) LIKE '%manifest%'
          )
          AND conname NOT IN ('lib_snapshot_retention_policy_check', 'lib_snapshot_bytes_reclaimed_check')
    LOOP
        EXECUTE format('ALTER TABLE fs.lib_snapshot DROP CONSTRAINT %I', r.conname);
    END LOOP;
END $$;

ALTER TABLE fs.lib_snapshot
    ADD CONSTRAINT lib_snapshot_state_chk
        CHECK (state IN ('building', 'sealed', 'failed', 'superseded', 'quarantined', 'pruned')),
    ADD CONSTRAINT lib_snapshot_manifest_chk
        CHECK (
            (state = 'sealed' AND manifest IS NOT NULL)
            OR (state IN ('building', 'failed') AND manifest IS NULL)
            OR (state IN ('superseded', 'quarantined', 'pruned'))
        ),
    ADD CONSTRAINT lib_snapshot_sealed_inv_chk
        CHECK (
            state <> 'sealed'
            OR (
                inventory_proof IS NOT NULL
                AND (
                    (inventory = 'complete' AND expected IS NOT NULL)
                    OR (inventory = 'partial' AND reason IS NOT NULL)
                )
            )
        ),
    ADD CONSTRAINT lib_snapshot_pruned_meta_chk
        CHECK (
            (state = 'pruned') = (pruned_at IS NOT NULL)
            AND (state <> 'pruned' OR pruned_reason IS NOT NULL)
        ),
    ADD CONSTRAINT lib_snapshot_not_self_superseded_chk
        CHECK (superseded_by IS NULL OR superseded_by <> snap);

CREATE INDEX lib_snapshot_lifecycle_idx
    ON fs.lib_snapshot (state, lifecycle_updated_at)
    WHERE state IN ('superseded', 'quarantined', 'pruned');

CREATE INDEX lib_snapshot_superseded_by_idx
    ON fs.lib_snapshot (superseded_by)
    WHERE superseded_by IS NOT NULL;

-- Guard snapshot lifecycle transitions while keeping identity and proofs immutable.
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
        IF OLD.state = 'building' THEN
            PERFORM fs.demand(NEW.state IN ('building', 'sealed', 'failed'), 'bad snapshot transition');
        ELSIF OLD.state = 'sealed' THEN
            PERFORM fs.demand(NEW.state IN ('sealed', 'superseded', 'quarantined'), 'bad snapshot transition');
        ELSIF OLD.state = 'failed' THEN
            PERFORM fs.demand(NEW.state IN ('failed', 'quarantined', 'pruned'), 'bad snapshot transition');
        ELSIF OLD.state = 'superseded' THEN
            PERFORM fs.demand(NEW.state IN ('superseded', 'sealed', 'quarantined', 'pruned'), 'bad snapshot transition');
        ELSIF OLD.state = 'quarantined' THEN
            PERFORM fs.demand(NEW.state IN ('quarantined', 'pruned'), 'bad snapshot transition');
        END IF;
        IF NEW.state = 'pruned' THEN
            v_allow_gc := COALESCE(current_setting('unidock.allow_snapshot_gc', true), '') = 'on';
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

-- Update promote() so a replaced sealed snapshot transitions to 'superseded'.
CREATE OR REPLACE FUNCTION fs.promote(e bigint, r ident, s ident, previous ident)
RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    PERFORM fs.gate_lock_global_exclusive();
    PERFORM FROM fs.lib_gate WHERE ready AND epoch = e;
    PERFORM fs.demand(
        FOUND
        AND fs.path_ok(r)
        AND EXISTS (SELECT FROM fs.lib_snapshot WHERE snap = s AND rev = r AND state IN ('sealed', 'superseded')),
        'denied'
    );
    IF EXISTS (SELECT FROM fs.lib_head WHERE rev = r AND snap = s) THEN
        RETURN;
    END IF;
    PERFORM fs.demand((SELECT snap FROM fs.lib_head WHERE rev = r) IS NOT DISTINCT FROM previous, 'changed');
    UPDATE fs.lib_snapshot
    SET state = 'sealed',
        superseded_by = NULL,
        lifecycle_updated_at = clock_timestamp()
    WHERE snap = s
      AND rev = r
      AND state = 'superseded';
    INSERT INTO fs.lib_head VALUES (r, s)
        ON CONFLICT (rev) DO UPDATE SET snap = excluded.snap;
    IF previous IS NOT NULL AND previous <> s THEN
        UPDATE fs.lib_snapshot
        SET state = 'superseded',
            superseded_by = s,
            lifecycle_updated_at = clock_timestamp()
        WHERE snap = previous
          AND rev = r
          AND state = 'sealed';
    END IF;
    UPDATE fs.lib_gate SET catalog_epoch = catalog_epoch + 1;
    INSERT INTO fs.wrk_event(eid, rev, snap, kind, epoch, proof, head_generation)
        SELECT uuidv7()::text, r, s, 'head.promoted', e, manifest, (SELECT catalog_epoch FROM fs.lib_gate)
        FROM fs.lib_snapshot
        WHERE snap = s;
END $$;

-- Allow unpruned superseded snapshots on dispute reporting and in-flight/historical runs.
CREATE OR REPLACE FUNCTION fs.report_issue(
    e bigint,
    k ident,
    who ident,
    cmd ident,
    s ident,
    node_id ident,
    category text,
    p digest
) RETURNS ident LANGUAGE plpgsql AS $$
DECLARE
    x fs.pol_finding;
BEGIN
    PERFORM fs.gate_lock_global_exclusive();
    PERFORM FROM fs.lib_gate WHERE ready AND epoch = e;
    PERFORM fs.demand(FOUND, 'stale policy');
    PERFORM fs.demand(
        EXISTS (SELECT FROM fs.lib_snapshot WHERE snap = s AND state IN ('sealed', 'superseded') AND fs.path_ok(rev)),
        'denied'
    );
    SELECT * INTO x FROM fs.pol_finding WHERE reporter = who AND command = cmd;
    IF FOUND THEN
        PERFORM fs.demand((x.snap, x.root, x.kind, x.proof) = (s, node_id, category, p), 'issue conflict');
        RETURN x.issue;
    END IF;
    INSERT INTO fs.pol_finding VALUES (k, who, cmd, s, node_id, category, p, 'open', NULL, NULL);
    WITH RECURSIVE reach(n) AS (
        SELECT node_id::text COLLATE "C"
        UNION
        SELECT d.result::text COLLATE "C"
        FROM fs.pol_influence d
        JOIN reach z ON z.n = d.basis
        WHERE d.snap = s
    )
    INSERT INTO fs.pol_affected_node
    SELECT k, n FROM reach
    UNION
    SELECT k, '*'
    WHERE node_id = '*'
       OR NOT EXISTS (SELECT FROM fs.pol_influence WHERE snap = s AND basis = node_id);
    UPDATE fs.lib_gate SET catalog_epoch = catalog_epoch + 1;
    PERFORM fs.quality_event(k, p);
    RETURN k;
END $$;

CREATE OR REPLACE FUNCTION fs.open_run(
    e bigint,
    id ident,
    s ident,
    who ident,
    profile_id digest,
    k ident,
    fp digest,
    selection jsonb
) RETURNS ident LANGUAGE plpgsql AS $$
DECLARE
    chosen ident;
BEGIN
    PERFORM fs.guard(e);
    PERFORM FROM fs.lib_snapshot WHERE snap = s FOR UPDATE;
    PERFORM fs.demand(
        FOUND
        AND EXISTS (
            SELECT FROM fs.lib_snapshot
            WHERE snap = s AND state IN ('sealed', 'superseded') AND fs.path_ok(rev)
        )
        AND EXISTS (SELECT FROM fs.lib_handler WHERE spec = profile_id AND kind = 'profile' AND status = 'enabled'),
        'denied'
    );
    SELECT run INTO chosen
    FROM fs.wrk_run
    WHERE request_sha = fp AND snap = s AND actor = who AND profile = profile_id AND scope = selection;
    IF NOT FOUND THEN
        INSERT INTO fs.wrk_run VALUES (id, s, who, profile_id, fp, NULL, selection, e, 'planning');
        chosen := id;
    END IF;
    INSERT INTO fs.wrk_request VALUES (who, k, chosen) ON CONFLICT DO NOTHING;
    PERFORM fs.demand(
        EXISTS (SELECT FROM fs.wrk_request WHERE actor = who AND key = k AND run = chosen),
        'run conflict'
    );
    RETURN chosen;
END $$;

CREATE OR REPLACE FUNCTION fs.eligible(j ident, e bigint) RETURNS boolean LANGUAGE sql STABLE AS $$
    SELECT EXISTS (
        SELECT FROM fs.wrk_job q
        JOIN fs.wrk_run u ON u.run = q.run
        JOIN fs.lib_snapshot s ON s.snap = q.snap
        JOIN fs.lib_handler h ON h.spec = u.profile
        WHERE q.job = j
          AND q.epoch = e
          AND u.epoch = e
          AND u.state = 'active'
          AND h.status = 'enabled'
          AND s.state IN ('sealed', 'superseded')
          AND fs.path_ok(s.rev)
    )
    AND EXISTS (SELECT FROM fs.wrk_input WHERE job = j AND role = 'target')
    AND NOT EXISTS (
        SELECT FROM fs.wrk_input i
        JOIN fs.lib_snapshot s USING (snap)
        WHERE i.job = j
          AND (
              s.state NOT IN ('sealed', 'superseded')
              OR NOT fs.path_ok(s.rev)
              OR NOT fs.readable(i.snap, i.ref)
          )
    )
$$;

CREATE OR REPLACE FUNCTION fs.claim(e bigint, w ident, ttl integer) RETURNS SETOF fs.wrk_job LANGUAGE plpgsql AS $$
BEGIN
    PERFORM fs.guard(e);
    PERFORM fs.demand(ttl BETWEEN 1 AND 900, 'ttl');
    RETURN QUERY WITH pick AS (
        SELECT j.job
        FROM fs.wrk_job j
        JOIN fs.lib_snapshot s USING (snap)
        LEFT JOIN fs.wrk_run u ON u.run = j.run
        WHERE j.epoch = e
          AND j.state = 'ready'
          AND j.due <= clock_timestamp()
          AND fs.path_ok(s.rev)
          AND (
              j.stage <> 'ocr'
              OR EXISTS (
                  SELECT FROM fs.wrk_job b
                  WHERE (b.snap, b.part, b.stage, b.state) = (j.snap, j.part, 'read', 'done')
              )
          )
          AND (
              (
                  j.run IS NULL
                  AND s.state = 'building'
                  AND EXISTS (
                      SELECT FROM fs.lib_handler
                      WHERE spec = s.reader AND kind = 'reader' AND status = 'enabled'
                  )
              )
              OR (
                  s.state IN ('sealed', 'superseded')
                  AND u.state = 'active'
                  AND u.epoch = e
                  AND EXISTS (
                      SELECT FROM fs.lib_handler
                      WHERE spec = u.profile AND kind = 'profile' AND status = 'enabled'
                  )
              )
          )
          AND NOT EXISTS (
              SELECT FROM fs.wrk_dependency d
              JOIN fs.wrk_job p ON p.job = d.prior
              WHERE d.job = j.job AND p.state <> 'done'
          )
        ORDER BY j.due, j.job
        LIMIT 1
        FOR UPDATE OF j SKIP LOCKED
    )
    UPDATE fs.wrk_job j
    SET state = 'leased',
        worker = w,
        fence = j.fence + 1,
        expires = clock_timestamp() + make_interval(secs => ttl)
    FROM pick
    WHERE j.job = pick.job
    RETURNING j.*;
END $$;

-- Allow GC-guarded DELETE of fs.lib_block while keeping UPDATE and direct DELETE immutable.
DROP TRIGGER IF EXISTS immutable ON fs.lib_block;

CREATE FUNCTION fs.protect_lib_block_gc() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' AND COALESCE(current_setting('unidock.allow_snapshot_gc', true), '') = 'on' THEN
        RETURN OLD;
    END IF;
    RAISE EXCEPTION 'immutable lib_block';
END $$;

CREATE TRIGGER immutable
    BEFORE UPDATE OR DELETE ON fs.lib_block
    FOR EACH ROW EXECUTE FUNCTION fs.protect_lib_block_gc();

-- Replace strict FKs from lib_anchor and wrk_event to lib_block with BEFORE INSERT checks
-- so historical audit/anchor rows remain intact after compacting superseded lib_block payloads.
DO $$
DECLARE
    r record;
BEGIN
    FOR r IN
        SELECT conname, conrelid::regclass AS tbl
        FROM pg_catalog.pg_constraint
        WHERE confrelid = 'fs.lib_block'::regclass
          AND contype = 'f'
          AND conrelid IN ('fs.lib_anchor'::regclass, 'fs.wrk_event'::regclass)
    LOOP
        EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I', r.tbl, r.conname);
    END LOOP;
END $$;

CREATE FUNCTION fs.verify_block_exists_on_insert() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.part IS NOT NULL AND NEW.n IS NOT NULL THEN
        PERFORM fs.demand(
            EXISTS (
                SELECT 1
                FROM fs.lib_block b
                WHERE (b.snap, b.part, b.n) = (NEW.snap, NEW.part, NEW.n)
            ),
            'missing lib_block'
        );
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER verify_lib_block_ref
    BEFORE INSERT ON fs.lib_anchor
    FOR EACH ROW EXECUTE FUNCTION fs.verify_block_exists_on_insert();

CREATE TRIGGER verify_lib_block_ref
    BEFORE INSERT ON fs.wrk_event
    FOR EACH ROW EXECUTE FUNCTION fs.verify_block_exists_on_insert();

-- Lifecycle management helpers under the 011 advisory-lock hierarchy.
CREATE FUNCTION fs.pin_snapshot(
    e bigint,
    s ident,
    why ident,
    actor_id ident,
    p digest
) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    PERFORM fs.gate_lock_global_exclusive();
    PERFORM FROM fs.lib_gate WHERE ready AND epoch = e;
    PERFORM fs.demand(FOUND, 'stale policy');
    UPDATE fs.lib_snapshot
    SET pin_reason = why,
        lifecycle_updated_at = clock_timestamp()
    WHERE snap = s
      AND state <> 'pruned';
    PERFORM fs.demand(FOUND, 'snapshot unavailable');
    INSERT INTO fs.lib_audit(actor, action, object_id, decision, epoch, proof)
    VALUES (actor_id, 'pin_snapshot', s, 'pinned', e, p);
END $$;

CREATE FUNCTION fs.quarantine_snapshot(
    e bigint,
    s ident,
    why ident,
    actor_id ident,
    p digest
) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    PERFORM fs.gate_lock_global_exclusive();
    PERFORM FROM fs.lib_gate WHERE ready AND epoch = e;
    PERFORM fs.demand(FOUND, 'stale policy');
    PERFORM fs.demand(
        NOT EXISTS (SELECT 1 FROM fs.lib_head WHERE snap = s),
        'cannot quarantine head'
    );
    UPDATE fs.lib_snapshot
    SET state = 'quarantined',
        reason = why,
        lifecycle_updated_at = clock_timestamp()
    WHERE snap = s
      AND state IN ('sealed', 'failed', 'superseded');
    PERFORM fs.demand(FOUND, 'snapshot unavailable');
    INSERT INTO fs.lib_audit(actor, action, object_id, decision, epoch, proof)
    VALUES (actor_id, 'quarantine_snapshot', s, 'quarantined', e, p);
END $$;

CREATE FUNCTION fs.set_snapshot_retention_policy(
    e bigint,
    s ident,
    policy text,
    actor_id ident,
    p digest
) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    PERFORM fs.gate_lock_global_exclusive();
    PERFORM FROM fs.lib_gate WHERE ready AND epoch = e;
    PERFORM fs.demand(FOUND, 'stale policy');
    PERFORM fs.demand(policy IN ('keep', 'compact_superseded'), 'bad retention policy');
    UPDATE fs.lib_snapshot
    SET retention_policy = policy,
        lifecycle_updated_at = clock_timestamp()
    WHERE snap = s
      AND state <> 'pruned';
    PERFORM fs.demand(FOUND, 'snapshot unavailable');
    INSERT INTO fs.lib_audit(actor, action, object_id, decision, epoch, proof)
    VALUES (actor_id, 'set_retention_policy', s, policy, e, p);
END $$;

-- Safe compaction of superseded/quarantined lib_block payloads.
-- Fail-closed D13 default: retention_policy='keep' and p_dry_run=true.
CREATE FUNCTION fs.compact_superseded_snapshots(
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
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, fs, pg_temp AS $$
DECLARE
    v_epoch bigint;
    v_gate_retention text;
    v_cutoff timestamptz;
    v_rec record;
    v_blocks bigint;
    v_bytes bigint;
    v_proof digest;
BEGIN
    PERFORM fs.gate_lock_global_shared();
    SELECT g.epoch, g.retention_policy
    INTO v_epoch, v_gate_retention
    FROM fs.lib_gate g
    WHERE g.singleton AND g.ready;
    PERFORM fs.demand(FOUND, 'gate closed');
    PERFORM fs.demand(p_older_than >= interval '0 seconds', 'negative grace window');
    PERFORM fs.demand(p_limit BETWEEN 1 AND 10000, 'invalid gc limit');

    v_cutoff := clock_timestamp() - p_older_than;

    FOR v_rec IN
        SELECT s.snap, s.rev, s.state, s.manifest, r.doc
        FROM fs.lib_snapshot s
        JOIN fs.lib_revision r ON r.rev = s.rev
        WHERE s.state IN ('superseded', 'quarantined')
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
        PERFORM fs.gate_lock_doc_exclusive('gc', v_rec.doc);

        SELECT count(*)::bigint, COALESCE(sum(octet_length(b.body)), 0)::bigint
        INTO v_blocks, v_bytes
        FROM fs.lib_block b
        WHERE b.snap = v_rec.snap;

        IF p_dry_run THEN
            snap := v_rec.snap;
            rev := v_rec.rev;
            prev_state := v_rec.state;
            blocks_deleted := v_blocks;
            bytes_reclaimed := v_bytes;
            dry_run := true;
            action := 'would_prune';
            RETURN NEXT;
        ELSE
            PERFORM set_config('unidock.allow_snapshot_gc', 'on', true);
            DELETE FROM fs.lib_block b WHERE b.snap = v_rec.snap;
            UPDATE fs.lib_snapshot ls
            SET state = 'pruned',
                pruned_at = clock_timestamp(),
                pruned_reason = 'compact_superseded',
                bytes_reclaimed = v_bytes,
                lifecycle_updated_at = clock_timestamp()
            WHERE ls.snap = v_rec.snap;
            v_proof := COALESCE(v_rec.manifest, sha256(convert_to(v_rec.snap, 'UTF8')));
            INSERT INTO fs.lib_audit(actor, action, object_id, decision, epoch, proof)
            VALUES ('snapshot_gc', 'compact_superseded_snapshot', v_rec.snap, 'pruned', v_epoch, v_proof);

            snap := v_rec.snap;
            rev := v_rec.rev;
            prev_state := v_rec.state;
            blocks_deleted := v_blocks;
            bytes_reclaimed := v_bytes;
            dry_run := false;
            action := 'pruned';
            RETURN NEXT;
        END IF;
    END LOOP;
END $$;

-- Read-only storage bloat summary view (security_invoker = true).
CREATE VIEW fs.v_storage_bloat_summary WITH (security_invoker = true) AS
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
    (SELECT COALESCE(sum(s.bytes_reclaimed), 0)::bigint FROM fs.lib_snapshot s WHERE s.state = 'pruned') AS total_bytes_reclaimed,
    pg_table_size('fs.lib_block'::regclass)::bigint AS lib_block_table_bytes,
    pg_indexes_size('fs.lib_block'::regclass)::bigint AS lib_block_index_bytes,
    (SELECT count(*)::bigint FROM fs.wrk_job) AS wrk_job_rows,
    pg_total_relation_size('fs.wrk_job'::regclass)::bigint AS wrk_job_total_bytes,
    (SELECT count(*)::bigint FROM fs.wrk_attempt) AS wrk_attempt_rows,
    pg_total_relation_size('fs.wrk_attempt'::regclass)::bigint AS wrk_attempt_total_bytes,
    (SELECT count(*)::bigint FROM fs.wrk_delivery) AS wrk_delivery_rows,
    (SELECT count(*)::bigint FROM fs.wrk_delivery WHERE ack IS NULL) AS wrk_delivery_unacked_rows,
    pg_total_relation_size('fs.wrk_delivery'::regclass)::bigint AS wrk_delivery_total_bytes;

GRANT SELECT ON fs.v_storage_bloat_summary TO fs_coordinator;
GRANT EXECUTE ON FUNCTION
    fs.pin_snapshot(bigint, ident, ident, ident, digest),
    fs.quarantine_snapshot(bigint, ident, ident, ident, digest),
    fs.set_snapshot_retention_policy(bigint, ident, text, ident, digest),
    fs.compact_superseded_snapshots(interval, integer, boolean)
TO fs_coordinator;
