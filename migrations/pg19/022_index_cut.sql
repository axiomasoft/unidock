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
    SELECT active_index, epoch, acl_epoch, incarnation_id, watermark
    INTO NEW.parent_gen, NEW.built_epoch, NEW.built_acl, NEW.built_incarnation, NEW.built_watermark
    FROM fs.lib_gate WHERE ready AND catalog_epoch >= NEW.cut;
    PERFORM fs.demand(FOUND, 'stale index');
    RETURN NEW;
END $$;
CREATE TRIGGER pin_index_cut BEFORE INSERT ON fs.srch_generation
FOR EACH ROW EXECUTE FUNCTION fs.pin_index_cut();

-- Published rows are immutable to the coordinator. Detect partial cleanup of
-- references and all five physical projections before reusing a retired cut.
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
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, fs, pg_temp AS $$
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
        PERFORM fs.demand(NOT EXISTS (
            SELECT FROM (
                SELECT candidate.restored_from AS gen
                UNION SELECT entry_gen FROM fs.srch_index_member WHERE gen = g
            ) AS needed LEFT JOIN fs.srch_generation AS origin USING (gen)
            WHERE origin.storage_totals IS DISTINCT FROM fs.index_storage_totals(needed.gen)
        ), 'index was pruned');
        INSERT INTO fs.lib_audit (actor, action, object_id, decision, epoch, proof)
        VALUES (candidate.built_by, 'rollback_index', g::text, 'published', e, p);
    END IF;
    UPDATE fs.srch_generation SET state = 'published', proof = p,
        storage_totals = fs.index_storage_totals(g) WHERE gen = g;
    UPDATE fs.srch_generation SET state = 'retired' WHERE gen = candidate.parent_gen;
    UPDATE fs.lib_gate SET active_index = g;
END $$;
