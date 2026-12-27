-- Domain lib_/wrk_/hst_/pol_/rev_: missing high-value operational & revocation indexes,
-- cross-tenant lineage & CYCLE DAG guards, and tightened parent-artifact RLS.
-- Append-only migration; published 001..014 remain immutable.

-- Family cohort isolation & training eligibility lookup indexes.
CREATE INDEX rev_provenance_family_cohort_idx
    ON fs.rev_provenance (family, cohort);
CREATE INDEX rev_training_permission_issue_idx
    ON fs.rev_training_permission (issue, expires);
CREATE INDEX rev_amendment_job_idx
    ON fs.rev_amendment (job, item);

-- Snapshot head reverse lookup and outbox/event filtering indexes.
CREATE INDEX lib_head_snap_idx
    ON fs.lib_head (snap);
CREATE INDEX wrk_event_rev_kind_idx
    ON fs.wrk_event (rev, kind);
CREATE INDEX wrk_event_run_idx
    ON fs.wrk_event (run)
    WHERE run IS NOT NULL;

-- Origin containment GIN index accelerating revocation scans (origin @> ...).
CREATE INDEX hst_external_version_origin_gin_idx
    ON fs.hst_external_version USING gin (origin jsonb_path_ops);

-- Partial indexes accelerating epoch-bump invalidation on derived artifacts/lineage.
CREATE INDEX pol_derived_artifact_active_epoch_idx
    ON fs.pol_derived_artifact (gate_epoch)
    WHERE invalidated_at IS NULL;
CREATE INDEX pol_derived_artifact_inv_epoch_idx
    ON fs.pol_derived_artifact (invalidated_by_epoch)
    WHERE invalidated_by_epoch IS NOT NULL;
CREATE INDEX pol_derived_lineage_open_art_idx
    ON fs.pol_derived_lineage (artifact_id)
    WHERE invalidated_by_epoch IS NULL;

-- Reject cross-tenant lineage edges and multi-hop cycles in pol_derived_lineage (fail-closed DAG invariant).
CREATE FUNCTION fs.trg_reject_lineage_cycle() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, fs, pg_temp AS $$
DECLARE
    v_art_tenant ident;
    v_parent_tenant ident;
    v_has_cycle boolean := false;
BEGIN
    SELECT a.tenant INTO STRICT v_art_tenant
    FROM fs.pol_derived_artifact a
    WHERE a.artifact_id = NEW.artifact_id;
    PERFORM fs.demand(v_art_tenant = NEW.tenant, 'cross-tenant lineage artifact');

    IF NEW.parent_artifact_id IS NULL THEN
        RETURN NEW;
    END IF;

    SELECT p.tenant INTO STRICT v_parent_tenant
    FROM fs.pol_derived_artifact p
    WHERE p.artifact_id = NEW.parent_artifact_id;
    PERFORM fs.demand(v_parent_tenant = v_art_tenant, 'cross-tenant lineage parent');

    WITH RECURSIVE descendants(aid, depth) AS (
        SELECT NEW.artifact_id, 0
        UNION ALL
        SELECT l.artifact_id, d.depth + 1
        FROM fs.pol_derived_lineage l
        JOIN descendants d ON d.aid = l.parent_artifact_id
        WHERE d.depth < 2048
    ) CYCLE aid SET is_cycle USING path
    SELECT EXISTS (
        SELECT 1
        FROM descendants
        WHERE NOT is_cycle AND aid = NEW.parent_artifact_id
    ) INTO v_has_cycle;
    PERFORM fs.demand(NOT v_has_cycle, 'lineage cycle');
    RETURN NEW;
END $$;

CREATE TRIGGER trg_pol_derived_lineage_no_cycle
    BEFORE INSERT OR UPDATE OF artifact_id, parent_artifact_id, tenant ON fs.pol_derived_lineage
    FOR EACH ROW
    EXECUTE FUNCTION fs.trg_reject_lineage_cycle();

-- Tighten pol_derived_lineage FORCE RLS so source_rev IS NULL edges require an in-scope parent artifact.
DROP POLICY tenant_rev_isolation ON fs.pol_derived_lineage;
CREATE POLICY tenant_rev_isolation ON fs.pol_derived_lineage
    USING (
        CASE
            WHEN COALESCE(current_setting('app.require_rev_scope', true), '') = 'on' THEN
                fs.current_tenant_scope() IS NOT NULL
                AND tenant = fs.current_tenant_scope()
                AND (source_rev IS NOT NULL OR parent_artifact_id IS NOT NULL)
                AND (source_rev IS NULL OR fs.allowed_rev_match(source_rev))
                AND (
                    parent_artifact_id IS NULL
                    OR fs.artifact_within_rev_scope(parent_artifact_id)
                )
            ELSE
                COALESCE(fs.current_tenant_scope(), tenant) = tenant
        END
    )
    WITH CHECK (
        CASE
            WHEN COALESCE(current_setting('app.require_rev_scope', true), '') = 'on' THEN
                fs.current_tenant_scope() IS NOT NULL
                AND tenant = fs.current_tenant_scope()
                AND (source_rev IS NOT NULL OR parent_artifact_id IS NOT NULL)
                AND (source_rev IS NULL OR fs.allowed_rev_match(source_rev))
                AND (
                    parent_artifact_id IS NULL
                    OR fs.artifact_within_rev_scope(parent_artifact_id)
                )
            ELSE
                COALESCE(fs.current_tenant_scope(), tenant) = tenant
        END
    );

-- Upgrade transitive_revs sync trigger to use bounded PG 19 CYCLE detection.
CREATE OR REPLACE FUNCTION fs.trg_sync_artifact_transitive_revs() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, fs, pg_temp AS $$
DECLARE
    v_add_revs text[] := '{}'::text[];
BEGIN
    IF NEW.source_rev IS NOT NULL THEN
        v_add_revs := ARRAY[NEW.source_rev::text];
    END IF;
    IF NEW.parent_artifact_id IS NOT NULL THEN
        SELECT COALESCE(v_add_revs || pa.transitive_revs, v_add_revs)
        INTO v_add_revs
        FROM fs.pol_derived_artifact pa
        WHERE pa.artifact_id = NEW.parent_artifact_id;
    END IF;
    IF cardinality(v_add_revs) > 0 THEN
        WITH RECURSIVE downstream(aid, depth) AS (
            SELECT NEW.artifact_id, 0
            UNION ALL
            SELECT l.artifact_id, d.depth + 1
            FROM fs.pol_derived_lineage l
            JOIN downstream d ON d.aid = l.parent_artifact_id
            WHERE d.depth < 2048
        ) CYCLE aid SET is_cycle USING path,
        uniq_downstream AS (
            SELECT DISTINCT aid
            FROM downstream
            WHERE NOT is_cycle
        )
        UPDATE fs.pol_derived_artifact a
        SET transitive_revs = (
            SELECT COALESCE(array_agg(DISTINCT r ORDER BY r), '{}'::text[])
            FROM unnest(a.transitive_revs || v_add_revs) AS t(r)
        )
        FROM uniq_downstream d
        WHERE a.artifact_id = d.aid;
    END IF;
    RETURN NEW;
END $$;

-- Upgrade cascading prov:wasInvalidatedBy propagation to use bounded PG 19 CYCLE detection.
CREATE OR REPLACE FUNCTION fs.invalidate_derived_for_rev(
    p_rev ident,
    p_epoch bigint,
    p_reason ident DEFAULT 'rev_revoked'
) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, fs, pg_temp AS $$
DECLARE
    v_count integer;
BEGIN
    PERFORM fs.demand(p_epoch >= 1, 'bad epoch');
    WITH RECURSIVE impacted_walk(aid, depth) AS (
        SELECT DISTINCT l.artifact_id, 0
        FROM fs.pol_derived_lineage l
        WHERE l.source_rev = p_rev
        UNION ALL
        SELECT l.artifact_id, i.depth + 1
        FROM fs.pol_derived_lineage l
        JOIN impacted_walk i ON i.aid = l.parent_artifact_id
        WHERE i.depth < 2048
    ) CYCLE aid SET is_cycle USING path,
    impacted AS (
        SELECT DISTINCT aid
        FROM impacted_walk
        WHERE NOT is_cycle
    ),
    updated_arts AS (
        UPDATE fs.pol_derived_artifact a
        SET invalidated_at = COALESCE(a.invalidated_at, clock_timestamp()),
            invalidated_by_epoch = COALESCE(a.invalidated_by_epoch, p_epoch),
            invalidation_reason = COALESCE(a.invalidation_reason, p_reason)
        FROM impacted i
        WHERE a.artifact_id = i.aid
          AND a.invalidated_at IS NULL
        RETURNING a.artifact_id
    ),
    updated_lin AS (
        UPDATE fs.pol_derived_lineage l
        SET invalidated_by_epoch = COALESCE(l.invalidated_by_epoch, p_epoch)
        FROM impacted i
        WHERE l.artifact_id = i.aid
          AND l.invalidated_by_epoch IS NULL
    )
    SELECT count(*)::integer INTO v_count FROM updated_arts;
    RETURN v_count;
END $$;
