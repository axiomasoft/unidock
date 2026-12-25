-- Stage 20 consolidated schema migration (search 20.7, D12 20.8, bulk staging 20.9).
-- Immutable migrations 001..010 remain untouched.
BEGIN;
SET LOCAL search_path=fs,pg_catalog,pg_temp;

-- Section 1 (20.7): Russian morphological search (ru_unaccent), trigram (pg_trgm),
-- normalized numeric index (observation_number), overlapping chunk windows
-- (part_search_chunk), and per-tenant blob isolation (tenant_blob).
CREATE EXTENSION IF NOT EXISTS unaccent SCHEMA fs;
CREATE EXTENSION IF NOT EXISTS pg_trgm SCHEMA fs;

CREATE FUNCTION norm_ru(input text) RETURNS text
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
    SELECT translate(
        lower(fs.unaccent('fs.unaccent'::regdictionary, input)),
        'АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯё',
        'абвгдеежзийклмнопрстуфхцчшщъыьэюяе'
    )
$$;

-- Locale-independent Cyrillic -> ASCII key so pg_trgm indexes Russian text under LC_CTYPE=C.
CREATE FUNCTION trgm_key(input text) RETURNS text
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
    SELECT replace(replace(replace(replace(replace(replace(
        translate(
            fs.norm_ru(input),
            'абвгдезийклмнопрстуфхцыьъэ',
            'abvgdezijklmnoprstufhcyqwx'
        ),
        'ж', 'zh'), 'ч', 'ch'), 'ш', 'sh'), 'щ', 'shch'),
        'ю', 'yu'), 'я', 'ya')
$$;

CREATE TEXT SEARCH CONFIGURATION ru_unaccent (COPY = pg_catalog.russian);
ALTER TEXT SEARCH CONFIGURATION ru_unaccent
    ALTER MAPPING FOR hword, hword_part, word WITH fs.unaccent, pg_catalog.russian_stem;

CREATE INDEX terms_ru ON search_entry USING gin (to_tsvector('fs.ru_unaccent'::regconfig, body));
CREATE INDEX terms_trgm ON search_entry USING gin (trgm_key(body) fs.gin_trgm_ops);

-- Overlapping windows across adjacent block boundaries inside one part.
CREATE TABLE part_search_chunk (
    gen bigint REFERENCES generation,
    snap ident NOT NULL,
    part ident NOT NULL,
    chunk_no integer NOT NULL CHECK (chunk_no >= 0),
    anchor_from ident NOT NULL,
    anchor_to ident NOT NULL,
    body text NOT NULL CHECK (octet_length(body) <= 32768),
    source ident NOT NULL,
    PRIMARY KEY (gen, snap, part, chunk_no),
    FOREIGN KEY (snap, part) REFERENCES part,
    FOREIGN KEY (snap, anchor_from) REFERENCES anchor,
    FOREIGN KEY (snap, anchor_to) REFERENCES anchor
);
CREATE INDEX part_chunk_ru ON part_search_chunk USING gin (to_tsvector('fs.ru_unaccent'::regconfig, body));
CREATE INDEX part_chunk_trgm ON part_search_chunk USING gin (trgm_key(body) fs.gin_trgm_ops);
CREATE TRIGGER staging BEFORE INSERT ON part_search_chunk FOR EACH ROW EXECUTE FUNCTION staging_only();

-- Normalized numeric values extracted from Russian/international text & dimensions.
CREATE TABLE observation_number (
    gen bigint REFERENCES generation,
    snap ident NOT NULL,
    ref ident NOT NULL,
    fragment integer NOT NULL CHECK (fragment >= 0),
    ordinal integer NOT NULL CHECK (ordinal >= 0),
    raw_lexeme text NOT NULL,
    value numeric NOT NULL,
    unit text,
    dimension_group integer,
    PRIMARY KEY (gen, snap, ref, fragment, ordinal),
    FOREIGN KEY (snap, ref) REFERENCES anchor
);
CREATE INDEX obs_num_value ON observation_number (gen, value, snap, ref);
CREATE TRIGGER staging BEFORE INSERT ON observation_number FOR EACH ROW EXECUTE FUNCTION staging_only();

-- Per-tenant blob isolation preventing Harnik deduplication side-channel across mutually untrusted tenants (D04).
CREATE TABLE tenant_blob (
    tenant ident,
    sha digest,
    bytes bigint NOT NULL CHECK (bytes >= 0),
    blocked boolean NOT NULL DEFAULT false,
    PRIMARY KEY (tenant, sha)
);

GRANT SELECT, INSERT ON part_search_chunk, observation_number, tenant_blob TO fs_coordinator;
GRANT UPDATE (blocked) ON tenant_blob TO fs_coordinator;
GRANT EXECUTE ON FUNCTION norm_ru(text) TO fs_coordinator;
GRANT EXECUTE ON FUNCTION trgm_key(text) TO fs_coordinator;
REVOKE EXECUTE ON FUNCTION norm_ru(text) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION trgm_key(text) FROM PUBLIC;

-- Section 2 (20.8): Closing D12 (versioned extension registration, narrowing-only contract,
-- and policy rollback with mandatory epoch bump).
CREATE TABLE extension_registration (
    spec digest PRIMARY KEY REFERENCES handler,
    family ident NOT NULL,
    version ident NOT NULL,
    kind text NOT NULL CHECK (kind IN ('rust_handler', 'local_ipc', 'domain_module')),
    rules_version ident NOT NULL,
    result_schema ident NOT NULL,
    narrowing_only boolean NOT NULL DEFAULT true CHECK (narrowing_only = true),
    registered_by ident NOT NULL,
    registered_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (family, version)
);

CREATE TABLE policy_history (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    action text NOT NULL CHECK (action IN ('activate', 'rollback')),
    from_policy digest REFERENCES policy_version,
    to_policy digest NOT NULL REFERENCES policy_version,
    from_epoch bigint NOT NULL CHECK (from_epoch > 0),
    to_epoch bigint NOT NULL CHECK (to_epoch > from_epoch),
    actor ident NOT NULL,
    reason ident NOT NULL,
    proof digest NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TRIGGER immutable BEFORE UPDATE OR DELETE ON policy_history FOR EACH ROW EXECUTE FUNCTION protect();

CREATE FUNCTION register_extension(
    e bigint,
    h_spec digest,
    h_family ident,
    h_version ident,
    h_kind text,
    h_rules ident,
    h_schema ident,
    h_manifest jsonb,
    actor_id ident
) RETURNS digest
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM guard(e);
    PERFORM demand(h_kind IN ('rust_handler', 'local_ipc', 'domain_module'), 'bad extension kind');
    PERFORM demand(jsonb_typeof(h_manifest) = 'object', 'bad manifest');
    INSERT INTO handler (spec, family, version, kind, manifest, status)
    VALUES (h_spec, h_family, h_version, 'profile', h_manifest, 'enabled')
    ON CONFLICT (spec) DO NOTHING;
    IF EXISTS (SELECT FROM extension_registration WHERE spec = h_spec) THEN
        PERFORM demand(
            EXISTS (
                SELECT FROM extension_registration
                WHERE spec = h_spec AND family = h_family AND version = h_version
                  AND kind = h_kind AND rules_version = h_rules AND result_schema = h_schema
            ),
            'extension conflict'
        );
        RETURN h_spec;
    END IF;
    INSERT INTO extension_registration (spec, family, version, kind, rules_version, result_schema, narrowing_only, registered_by)
    VALUES (h_spec, h_family, h_version, h_kind, h_rules, h_schema, true, actor_id);
    INSERT INTO audit (actor, action, object_id, decision, epoch, proof)
    VALUES (actor_id, 'extension_register', h_family, 'enabled', e, h_spec);
    RETURN h_spec;
END $$;

-- Rolling back policy MUST strictly advance epoch so no stale permit can survive (D12).
CREATE FUNCTION rollback_policy(
    e bigint,
    target_pol digest,
    actor_id ident,
    w ident,
    why ident,
    p digest
) RETURNS bigint
LANGUAGE plpgsql AS $$
DECLARE
    current_pol digest;
    next_epoch bigint;
BEGIN
    SELECT policy_sha INTO current_pol FROM gate WHERE singleton AND ready AND epoch = e FOR UPDATE;
    PERFORM demand(FOUND, 'stale policy');
    PERFORM demand(EXISTS (SELECT FROM policy_version WHERE spec = target_pol), 'unknown policy');
    next_epoch := e + 1;
    UPDATE gate
    SET epoch = next_epoch,
        catalog_epoch = catalog_epoch + 1,
        policy_sha = target_pol,
        watermark = w
    WHERE singleton;
    UPDATE release_vote
    SET withdrawn = p
    WHERE withdrawn IS NULL;
    INSERT INTO policy_history (action, from_policy, to_policy, from_epoch, to_epoch, actor, reason, proof)
    VALUES ('rollback', current_pol, target_pol, e, next_epoch, actor_id, why, p);
    INSERT INTO audit (actor, action, object_id, decision, epoch, proof)
    VALUES (actor_id, 'policy_rollback', why, 'bumped', next_epoch, p);
    RETURN next_epoch;
END $$;

GRANT SELECT, INSERT ON extension_registration, policy_history TO fs_coordinator;
GRANT UPDATE (policy_sha) ON gate TO fs_coordinator;
GRANT EXECUTE ON FUNCTION register_extension(bigint, digest, ident, ident, text, ident, ident, jsonb, ident) TO fs_coordinator;
GRANT EXECUTE ON FUNCTION rollback_policy(bigint, digest, ident, ident, ident, digest) TO fs_coordinator;
REVOKE EXECUTE ON FUNCTION register_extension(bigint, digest, ident, ident, text, ident, ident, jsonb, ident) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION rollback_policy(bigint, digest, ident, ident, ident, digest) FROM PUBLIC;

-- Section 3 (20.9): Bulk-flow optimizations — UNLOGGED OCR staging (TRUNCATE),
-- list-partitioned search staging (DROP PARTITION), and NOT VALID -> VALIDATE CONSTRAINT.
-- Zero-WAL temporary staging table for intermediate OCR batches (cleared via TRUNCATE).
CREATE UNLOGGED TABLE ocr_staging (
    snap ident NOT NULL,
    part ident NOT NULL,
    page_no integer NOT NULL CHECK (page_no >= 1),
    seq integer NOT NULL CHECK (seq >= 0),
    payload jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (snap, part, page_no, seq)
);

-- Partitioned staging table for generation rebuilds without vacuum bloat.
CREATE TABLE search_entry_stage (
    gen bigint NOT NULL,
    snap ident NOT NULL,
    ref ident NOT NULL,
    fragment integer NOT NULL CHECK (fragment >= 0),
    body text NOT NULL CHECK (octet_length(body) <= 32768),
    mapping jsonb NOT NULL,
    PRIMARY KEY (gen, snap, ref, fragment)
) PARTITION BY LIST (gen);

CREATE FUNCTION attach_search_stage(gen_id bigint) RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = fs, pg_catalog, pg_temp AS $$
DECLARE
    part_name text;
BEGIN
    PERFORM demand(gen_id > 0, 'invalid generation');
    part_name := 'search_entry_stage_g' || gen_id::text;
    EXECUTE format(
        'CREATE TABLE IF NOT EXISTS fs.%I PARTITION OF fs.search_entry_stage FOR VALUES IN (%L)',
        part_name,
        gen_id
    );
    RETURN part_name;
END $$;

CREATE FUNCTION drop_search_stage(gen_id bigint) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = fs, pg_catalog, pg_temp AS $$
DECLARE
    part_name text;
BEGIN
    PERFORM demand(gen_id > 0, 'invalid generation');
    part_name := 'search_entry_stage_g' || gen_id::text;
    EXECUTE format('DROP TABLE IF EXISTS fs.%I', part_name);
END $$;

-- Zero-downtime constraint migration pattern (NOT VALID followed by VALIDATE).
ALTER TABLE observation_number
    ADD CONSTRAINT obs_num_lexeme_len CHECK (char_length(raw_lexeme) BETWEEN 1 AND 128) NOT VALID;
ALTER TABLE observation_number
    VALIDATE CONSTRAINT obs_num_lexeme_len;

GRANT SELECT, INSERT, DELETE, TRUNCATE ON ocr_staging TO fs_coordinator;
GRANT SELECT, INSERT, DELETE ON search_entry_stage TO fs_coordinator;
GRANT EXECUTE ON FUNCTION attach_search_stage(bigint) TO fs_coordinator;
GRANT EXECUTE ON FUNCTION drop_search_stage(bigint) TO fs_coordinator;
REVOKE EXECUTE ON FUNCTION attach_search_stage(bigint) FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION drop_search_stage(bigint) FROM PUBLIC;
COMMIT;
