-- Domain pol_: derived artifact registry, W3C PROV-DM lineage DAG,
-- FORCE RLS tenant and allowed_revs isolation, cascading invalidation
-- (prov:wasInvalidatedBy), content-addressed schema cache, and
-- security_invoker view fs.v_valid_artifacts.
-- Append-only migration; published 001..013 remain immutable.

CREATE FUNCTION fs.current_tenant_scope() RETURNS text
LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
    SELECT COALESCE(
        NULLIF(current_setting('app.tenant_id', true), ''),
        NULLIF(current_setting('unidock.tenant', true), '')
    )
$$;

CREATE FUNCTION fs.allowed_rev_match(p_rev text) RETURNS boolean
LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
    SELECT CASE
        WHEN NULLIF(current_setting('app.allowed_revs', true), '') IS NOT NULL THEN
            p_rev = ANY(string_to_array(current_setting('app.allowed_revs', true), ','))
        ELSE
            COALESCE(current_setting('app.require_rev_scope', true), '') <> 'on'
    END
$$;

CREATE FUNCTION fs.all_revs_allowed(p_revs text[]) RETURNS boolean
LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
    SELECT CASE
        WHEN COALESCE(current_setting('app.require_rev_scope', true), '') <> 'on' THEN
            true
        WHEN NULLIF(current_setting('app.allowed_revs', true), '') IS NULL THEN
            false
        ELSE
            p_revs <@ string_to_array(current_setting('app.allowed_revs', true), ',')
    END
$$;

CREATE TABLE fs.pol_derived_artifact (
    artifact_id uuid NOT NULL DEFAULT uuidv7() PRIMARY KEY,
    tenant ident NOT NULL,
    module_family ident NOT NULL,
    module_version ident NOT NULL,
    task_id ident NOT NULL,
    gate_epoch bigint NOT NULL CHECK (gate_epoch >= 1),
    dag_merkle_sha256 digest NOT NULL,
    coverage_balanced boolean NOT NULL CHECK (coverage_balanced = true),
    payload jsonb NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    transitive_revs text[] NOT NULL DEFAULT '{}'::text[],
    invalidated_at timestamptz,
    invalidated_by_epoch bigint CHECK (invalidated_by_epoch IS NULL OR invalidated_by_epoch >= 1),
    invalidation_reason ident,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT pol_derived_artifact_invalidation_chk CHECK (
        (invalidated_at IS NULL) = (invalidated_by_epoch IS NULL)
    )
) WITH (fillfactor = 90);

CREATE INDEX pol_derived_artifact_tenant_idx
    ON fs.pol_derived_artifact (tenant, gate_epoch)
    WHERE invalidated_at IS NULL;
CREATE INDEX pol_derived_artifact_task_idx
    ON fs.pol_derived_artifact (task_id, module_family);

CREATE TABLE fs.pol_derived_lineage (
    lineage_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    artifact_id uuid NOT NULL REFERENCES fs.pol_derived_artifact(artifact_id),
    tenant ident NOT NULL,
    source_rev ident REFERENCES fs.lib_revision(rev),
    parent_artifact_id uuid REFERENCES fs.pol_derived_artifact(artifact_id),
    prov_role text NOT NULL CHECK (
        prov_role IN (
            'primary_value',
            'header_context',
            'modifier',
            'tax_rule',
            'unit_scale',
            'arithmetic_evidence',
            'reconciliation_input'
        )
    ),
    source_address jsonb NOT NULL CHECK (jsonb_typeof(source_address) = 'object'),
    recorded_epoch bigint NOT NULL CHECK (recorded_epoch >= 1),
    invalidated_by_epoch bigint CHECK (invalidated_by_epoch IS NULL OR invalidated_by_epoch >= 1),
    CONSTRAINT pol_derived_lineage_source_chk CHECK (
        source_rev IS NOT NULL OR parent_artifact_id IS NOT NULL
    ),
    CONSTRAINT pol_derived_lineage_no_self_chk CHECK (
        parent_artifact_id IS NULL OR parent_artifact_id <> artifact_id
    )
);

CREATE INDEX pol_derived_lineage_artifact_idx
    ON fs.pol_derived_lineage (artifact_id);
CREATE INDEX pol_derived_lineage_rev_idx
    ON fs.pol_derived_lineage (source_rev)
    WHERE source_rev IS NOT NULL;
CREATE INDEX pol_derived_lineage_parent_idx
    ON fs.pol_derived_lineage (parent_artifact_id)
    WHERE parent_artifact_id IS NOT NULL;
CREATE INDEX pol_derived_lineage_tenant_art_idx
    ON fs.pol_derived_lineage (tenant, artifact_id);

CREATE TABLE fs.pol_schema_cache (
    tenant ident NOT NULL,
    module_id ident NOT NULL,
    schema_version ident NOT NULL,
    k_schema digest NOT NULL,
    validated_decimal boolean NOT NULL CHECK (validated_decimal = true),
    mapping jsonb NOT NULL CHECK (jsonb_typeof(mapping) = 'object'),
    created_epoch bigint NOT NULL CHECK (created_epoch >= 1),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant, module_id, schema_version, k_schema)
);

-- Maintain transitive_revs directly on pol_derived_artifact so FORCE RLS checks
-- never lose visibility of a disallowed ancestor revision through cross-table RLS.
CREATE FUNCTION fs.trg_sync_artifact_transitive_revs() RETURNS trigger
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
        WITH RECURSIVE downstream(aid) AS (
            SELECT NEW.artifact_id
            UNION
            SELECT l.artifact_id
            FROM fs.pol_derived_lineage l
            JOIN downstream d ON d.aid = l.parent_artifact_id
        )
        UPDATE fs.pol_derived_artifact a
        SET transitive_revs = (
            SELECT COALESCE(array_agg(DISTINCT r ORDER BY r), '{}'::text[])
            FROM unnest(a.transitive_revs || v_add_revs) AS t(r)
        )
        FROM downstream d
        WHERE a.artifact_id = d.aid;
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER trg_pol_derived_lineage_sync_revs
    AFTER INSERT ON fs.pol_derived_lineage
    FOR EACH ROW
    EXECUTE FUNCTION fs.trg_sync_artifact_transitive_revs();

-- Verify transitive lineage health directly from transitive_revs + invalidation stamps.
CREATE FUNCTION fs.artifact_within_rev_scope(p_artifact_id uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, fs, pg_temp AS $$
    SELECT COALESCE(
        (SELECT fs.all_revs_allowed(a.transitive_revs) FROM fs.pol_derived_artifact a WHERE a.artifact_id = p_artifact_id),
        false
    )
$$;

CREATE FUNCTION fs.artifact_lineage_valid(p_artifact_id uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, fs, pg_temp AS $$
    SELECT EXISTS (
        SELECT 1
        FROM fs.pol_derived_artifact a
        WHERE a.artifact_id = p_artifact_id
          AND a.invalidated_at IS NULL
          AND a.invalidated_by_epoch IS NULL
          AND a.coverage_balanced
          AND NOT EXISTS (
              SELECT 1 FROM unnest(a.transitive_revs) AS t(rev)
              WHERE NOT fs.path_ok(t.rev)
          )
    )
$$;

-- Cascading prov:wasInvalidatedBy propagation across transitive parent_artifact_id edges.
CREATE FUNCTION fs.invalidate_derived_for_rev(
    p_rev ident,
    p_epoch bigint,
    p_reason ident DEFAULT 'rev_revoked'
) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, fs, pg_temp AS $$
DECLARE
    v_count integer;
BEGIN
    PERFORM fs.demand(p_epoch >= 1, 'bad epoch');
    WITH RECURSIVE impacted(aid) AS (
        SELECT DISTINCT l.artifact_id
        FROM fs.pol_derived_lineage l
        WHERE l.source_rev = p_rev
        UNION
        SELECT l.artifact_id
        FROM fs.pol_derived_lineage l
        JOIN impacted i ON i.aid = l.parent_artifact_id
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

CREATE FUNCTION fs.trg_invalidate_derived_rev() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, fs, pg_temp AS $$
DECLARE
    v_epoch bigint;
BEGIN
    SELECT COALESCE(epoch + 1, 1) INTO v_epoch FROM fs.lib_gate WHERE singleton;
    PERFORM fs.invalidate_derived_for_rev(NEW.rev, COALESCE(v_epoch, 1), 'rev_revoked');
    RETURN NEW;
END $$;

CREATE TRIGGER trg_invalidate_derived_on_rev_revoke
    AFTER UPDATE OF revoked ON fs.lib_revision
    FOR EACH ROW
    WHEN (NEW.revoked AND NOT OLD.revoked)
    EXECUTE FUNCTION fs.trg_invalidate_derived_rev();

CREATE FUNCTION fs.trg_invalidate_derived_epoch() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, fs, pg_temp AS $$
BEGIN
    UPDATE fs.pol_derived_artifact
    SET invalidated_at = clock_timestamp(),
        invalidated_by_epoch = NEW.epoch,
        invalidation_reason = 'gate_epoch_bumped'
    WHERE invalidated_at IS NULL
      AND gate_epoch < NEW.epoch;

    UPDATE fs.pol_derived_lineage l
    SET invalidated_by_epoch = NEW.epoch
    FROM fs.pol_derived_artifact a
    WHERE a.artifact_id = l.artifact_id
      AND a.invalidated_by_epoch = NEW.epoch
      AND l.invalidated_by_epoch IS NULL;
    RETURN NEW;
END $$;

CREATE TRIGGER trg_invalidate_derived_on_epoch_bump
    AFTER UPDATE OF epoch ON fs.lib_gate
    FOR EACH ROW
    WHEN (NEW.epoch > OLD.epoch)
    EXECUTE FUNCTION fs.trg_invalidate_derived_epoch();

-- Barrier 2: FORCE ROW LEVEL SECURITY on all derived artifact/lineage/cache tables.
ALTER TABLE fs.pol_derived_artifact ENABLE ROW LEVEL SECURITY;
ALTER TABLE fs.pol_derived_artifact FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_rev_isolation ON fs.pol_derived_artifact
    USING (
        CASE
            WHEN COALESCE(current_setting('app.require_rev_scope', true), '') = 'on' THEN
                fs.current_tenant_scope() IS NOT NULL
                AND tenant = fs.current_tenant_scope()
                AND fs.all_revs_allowed(transitive_revs)
            ELSE
                COALESCE(fs.current_tenant_scope(), tenant) = tenant
        END
    )
    WITH CHECK (
        CASE
            WHEN COALESCE(current_setting('app.require_rev_scope', true), '') = 'on' THEN
                fs.current_tenant_scope() IS NOT NULL
                AND tenant = fs.current_tenant_scope()
                AND fs.all_revs_allowed(transitive_revs)
            ELSE
                COALESCE(fs.current_tenant_scope(), tenant) = tenant
        END
    );

ALTER TABLE fs.pol_derived_lineage ENABLE ROW LEVEL SECURITY;
ALTER TABLE fs.pol_derived_lineage FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_rev_isolation ON fs.pol_derived_lineage
    USING (
        CASE
            WHEN COALESCE(current_setting('app.require_rev_scope', true), '') = 'on' THEN
                fs.current_tenant_scope() IS NOT NULL
                AND tenant = fs.current_tenant_scope()
                AND (source_rev IS NULL OR fs.allowed_rev_match(source_rev))
            ELSE
                COALESCE(fs.current_tenant_scope(), tenant) = tenant
        END
    )
    WITH CHECK (
        CASE
            WHEN COALESCE(current_setting('app.require_rev_scope', true), '') = 'on' THEN
                fs.current_tenant_scope() IS NOT NULL
                AND tenant = fs.current_tenant_scope()
                AND (source_rev IS NULL OR fs.allowed_rev_match(source_rev))
            ELSE
                COALESCE(fs.current_tenant_scope(), tenant) = tenant
        END
    );

ALTER TABLE fs.pol_schema_cache ENABLE ROW LEVEL SECURITY;
ALTER TABLE fs.pol_schema_cache FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON fs.pol_schema_cache
    USING (
        CASE
            WHEN COALESCE(current_setting('app.require_rev_scope', true), '') = 'on' THEN
                fs.current_tenant_scope() IS NOT NULL
                AND tenant = fs.current_tenant_scope()
            ELSE
                COALESCE(fs.current_tenant_scope(), tenant) = tenant
        END
    )
    WITH CHECK (
        CASE
            WHEN COALESCE(current_setting('app.require_rev_scope', true), '') = 'on' THEN
                fs.current_tenant_scope() IS NOT NULL
                AND tenant = fs.current_tenant_scope()
            ELSE
                COALESCE(fs.current_tenant_scope(), tenant) = tenant
        END
    );

-- Barrier 4: security_invoker view exposing only valid, balanced, non-invalidated artifacts.
CREATE VIEW fs.v_valid_artifacts WITH (security_invoker = true) AS
SELECT
    a.artifact_id,
    a.tenant,
    a.module_family,
    a.module_version,
    a.task_id,
    a.gate_epoch,
    a.dag_merkle_sha256,
    a.coverage_balanced,
    a.payload,
    a.created_at
FROM fs.pol_derived_artifact a
JOIN fs.lib_gate g ON g.singleton
WHERE g.ready
  AND a.invalidated_at IS NULL
  AND a.invalidated_by_epoch IS NULL
  AND a.coverage_balanced = true
  AND a.gate_epoch = g.epoch
  AND fs.artifact_lineage_valid(a.artifact_id);

-- Least-privilege grants: NO DELETE, NO TRUNCATE on derived lineage tables; no access for fs_binding/fs_ingress.
GRANT SELECT, INSERT, UPDATE ON
    fs.pol_derived_artifact,
    fs.pol_derived_lineage,
    fs.pol_schema_cache
TO fs_coordinator;
GRANT SELECT ON fs.v_valid_artifacts TO fs_coordinator;
GRANT USAGE ON SEQUENCE fs.pol_derived_lineage_lineage_id_seq TO fs_coordinator;
GRANT EXECUTE ON FUNCTION
    fs.current_tenant_scope(),
    fs.allowed_rev_match(text),
    fs.all_revs_allowed(text[]),
    fs.artifact_within_rev_scope(uuid),
    fs.artifact_lineage_valid(uuid),
    fs.invalidate_derived_for_rev(ident, bigint, ident)
TO fs_coordinator;
