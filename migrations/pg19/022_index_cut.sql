-- Old publications remain readable. Only builds pinned here can be switched.
-- Keep generation IDs as historical evidence even after a retired index is pruned.
ALTER TABLE fs.srch_generation
    ADD COLUMN parent_gen bigint,
    ADD COLUMN built_by fs.ident,
    ADD COLUMN built_epoch bigint,
    ADD COLUMN built_acl bigint,
    ADD COLUMN built_incarnation uuid,
    ADD COLUMN built_watermark fs.ident,
    ADD COLUMN restored_from bigint,
    ADD COLUMN storage_totals bigint[];

CREATE FUNCTION fs.pin_index_cut() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, fs, pg_temp AS $$
BEGIN
    PERFORM fs.gate_lock_global_shared();
    PERFORM fs.demand(NEW.state = 'building' AND NEW.cut > 0
        AND nullif(current_setting('unidock.tenant', true), '') IS NULL, 'invalid index build');
    NEW.storage_totals := NULL;
    SELECT active_index, epoch, acl_epoch, incarnation_id, watermark
    INTO NEW.parent_gen, NEW.built_epoch, NEW.built_acl, NEW.built_incarnation, NEW.built_watermark
    FROM fs.lib_gate WHERE ready AND catalog_epoch >= NEW.cut;
    PERFORM fs.demand(FOUND, 'stale index');
    RETURN NEW;
END $$;
CREATE TRIGGER pin_index_cut BEFORE INSERT ON fs.srch_generation
FOR EACH ROW EXECUTE FUNCTION fs.pin_index_cut();

-- PostgreSQL requires UPDATE on at least one column for the row locks in
-- staging_only(), stage_entry and publication. Keep only proof, which the
-- trigger below refuses to change without a state transition. The caller
-- cannot write state or the active pointer outside switch_index().
REVOKE UPDATE ON fs.srch_generation FROM fs_coordinator;
GRANT UPDATE (proof) ON fs.srch_generation TO fs_coordinator;
REVOKE UPDATE ON fs.lib_gate FROM fs_coordinator;
GRANT UPDATE (
    singleton, space, epoch, ready, watermark, catalog_epoch, policy_sha,
    incarnation_id, last_timeline_id, acl_epoch, retention_policy
) ON fs.lib_gate TO fs_coordinator;
CREATE FUNCTION fs.guard_index_generation() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, fs, pg_temp AS $$
BEGIN
    PERFORM fs.demand(
        (OLD.state = 'building' AND NEW.state = 'published' AND NEW.storage_totals IS NOT NULL)
        OR (OLD.state = 'published' AND NEW.state = 'retired' AND OLD.proof = NEW.proof
            AND OLD.storage_totals IS NOT DISTINCT FROM NEW.storage_totals),
        'invalid index transition');
    RETURN NEW;
END $$;
CREATE TRIGGER guard_index_generation BEFORE UPDATE ON fs.srch_generation
FOR EACH ROW EXECUTE FUNCTION fs.guard_index_generation();

-- Published rows are immutable to the coordinator. Detect partial cleanup of
-- references and all five physical projections before reusing a generation.
CREATE FUNCTION fs.index_storage_totals(g bigint) RETURNS bigint[]
LANGUAGE sql STABLE SECURITY INVOKER SET search_path = pg_catalog, fs, pg_temp AS $$
    SELECT ARRAY[
        (SELECT count(*) FROM fs.srch_index_member WHERE gen = g),
        (SELECT count(*) FROM fs.srch_entry WHERE gen = g),
        (SELECT count(*) FROM fs.srch_entry_tech_ext WHERE gen = g),
        (SELECT count(*) FROM fs.srch_part_chunk WHERE gen = g),
        (SELECT count(*) FROM fs.srch_observation_number WHERE gen = g),
        (SELECT count(*) FROM fs.srch_number_si_ext WHERE gen = g)
    ]
$$;
REVOKE EXECUTE ON FUNCTION fs.index_storage_totals(bigint) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION fs.index_storage_totals(bigint) TO fs_coordinator;

CREATE OR REPLACE FUNCTION fs.switch_index(e bigint, g bigint, p fs.digest) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, fs, pg_temp AS $$
DECLARE
    candidate fs.srch_generation;
BEGIN
    PERFORM fs.gate_lock_global_exclusive();
    SELECT n.* INTO candidate FROM fs.srch_generation AS n CROSS JOIN fs.lib_gate AS gate
    WHERE n.gen = g AND n.state = 'building' AND gate.ready AND gate.epoch = e
        AND n.parent_gen IS NOT DISTINCT FROM gate.active_index
        AND n.built_epoch = e AND n.built_acl = gate.acl_epoch
        AND n.built_incarnation = gate.incarnation_id AND n.built_watermark = gate.watermark
        AND n.cut <= gate.catalog_epoch AND (n.built_by IS NOT NULL OR n.cut = gate.catalog_epoch)
        AND nullif(current_setting('unidock.tenant', true), '') IS NULL
    FOR UPDATE OF n;
    PERFORM fs.demand(FOUND, 'stale index');

    IF candidate.restored_from IS NULL THEN
        PERFORM fs.demand(candidate.parent_gen IS NULL OR EXISTS (
            SELECT FROM fs.srch_generation WHERE gen = candidate.parent_gen
                AND state = 'published' AND cut <= candidate.cut
        ), 'index cut moved backwards');
    ELSE
        PERFORM fs.demand(EXISTS (
            SELECT FROM fs.srch_generation AS a JOIN fs.srch_generation AS r ON r.gen = a.parent_gen
            WHERE a.gen = candidate.parent_gen AND a.state = 'published' AND a.restored_from IS NULL
                AND r.gen = candidate.restored_from AND r.state = 'retired'
                AND a.built_by = candidate.built_by AND r.built_by = candidate.built_by
                AND r.recipe = candidate.recipe AND r.cut = candidate.cut
                AND r.built_epoch = e AND r.built_acl = candidate.built_acl
                AND r.built_incarnation = candidate.built_incarnation
                AND r.built_watermark = candidate.built_watermark
        ), 'stale index rollback');
        PERFORM fs.demand(NOT EXISTS (
            SELECT FROM (SELECT * FROM fs.srch_index_member WHERE gen = g) AS n
            FULL JOIN (SELECT * FROM fs.srch_index_member WHERE gen = candidate.restored_from) AS r
                USING (snap, entry_gen, proof, entries, incomplete)
            WHERE r.gen IS NULL OR n.gen IS NULL
        ), 'incomplete index rollback');
        INSERT INTO fs.lib_audit (actor, action, object_id, decision, epoch, proof)
        VALUES (candidate.built_by, 'rollback_index', g::text, 'published', e, p);
    END IF;
    -- Count each referenced physical generation once. A pre-022 reference
    -- lacks a baseline. Carry it only as incomplete until its source rebuilds.
    PERFORM fs.demand(NOT EXISTS (
        WITH needed AS MATERIALIZED (
            SELECT entry_gen AS gen, bool_and(incomplete) AS partial_only
            FROM fs.srch_index_member WHERE gen = g AND entry_gen <> g GROUP BY entry_gen
            UNION ALL
            SELECT candidate.restored_from, false WHERE candidate.restored_from IS NOT NULL
        )
        SELECT FROM needed LEFT JOIN fs.srch_generation AS origin USING (gen)
        WHERE origin.gen IS NULL OR origin.state = 'building' OR (
            NOT (candidate.restored_from IS NULL AND needed.partial_only AND origin.built_epoch IS NULL)
            AND origin.storage_totals IS DISTINCT FROM fs.index_storage_totals(needed.gen)
        )
    ), 'index was pruned');
    UPDATE fs.srch_generation SET state = 'published', proof = p,
        storage_totals = fs.index_storage_totals(g) WHERE gen = g;
    UPDATE fs.srch_generation SET state = 'retired' WHERE gen = candidate.parent_gen;
    UPDATE fs.lib_gate SET active_index = g;
END $$;
REVOKE EXECUTE ON FUNCTION fs.switch_index(bigint, bigint, fs.digest) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION fs.switch_index(bigint, bigint, fs.digest) TO fs_coordinator;
