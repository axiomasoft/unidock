-- Domain lib_/srch_: IR graph (16-way hash partitioned), append-only overlays,
-- raster blob references, page structural summaries, dict_int/ru_tech hybrid search,
-- covering lib_link indexes, and lib_block write policies.
-- Append-only migration; published 001..011 remain immutable.

-- 1. Structural IR node graph (coarse structural nodes, never individual words).
CREATE TABLE fs.lib_ir_node (
    snap ident NOT NULL REFERENCES fs.lib_snapshot(snap),
    node_id uuid NOT NULL DEFAULT uuidv7(),
    part ident NOT NULL,
    anchor_ref ident NOT NULL,
    kind text NOT NULL CHECK (
        kind IN (
            'document', 'subdocument', 'section', 'page',
            'table', 'row', 'cell', 'footnote',
            'stamp', 'callout', 'figure', 'caption'
        )
    ),
    parent_node_id uuid,
    ordinal integer NOT NULL DEFAULT 0 CHECK (ordinal >= 0),
    bbox_mpt integer[] CHECK (bbox_mpt IS NULL OR cardinality(bbox_mpt) = 4),
    structural_hash digest NOT NULL,
    attrs jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(attrs) = 'object'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (snap, node_id),
    FOREIGN KEY (snap, part) REFERENCES fs.lib_part(snap, part),
    FOREIGN KEY (snap, anchor_ref) REFERENCES fs.lib_anchor(snap, ref),
    FOREIGN KEY (snap, parent_node_id) REFERENCES fs.lib_ir_node(snap, node_id)
) PARTITION BY HASH (snap);

DO $$
DECLARE i integer;
BEGIN
    FOR i IN 0..15 LOOP
        EXECUTE format(
            'CREATE TABLE fs.lib_ir_node_p%s PARTITION OF fs.lib_ir_node FOR VALUES WITH (MODULUS 16, REMAINDER %s) WITH (fillfactor = 100)',
            lpad(i::text, 2, '0'), i
        );
    END LOOP;
END $$;

CREATE INDEX lib_ir_node_part_kind_ord_idx ON fs.lib_ir_node (snap, part, kind, ordinal);
CREATE INDEX lib_ir_node_anchor_idx ON fs.lib_ir_node (snap, anchor_ref);
CREATE INDEX lib_ir_node_parent_idx ON fs.lib_ir_node (snap, parent_node_id)
    WHERE parent_node_id IS NOT NULL;

-- 2. Structural IR edges (16 hash partitions by snap, no self-loops).
CREATE TABLE fs.lib_ir_edge (
    snap ident NOT NULL REFERENCES fs.lib_snapshot(snap),
    src_node_id uuid NOT NULL,
    dst_node_id uuid NOT NULL,
    relation text NOT NULL CHECK (
        relation IN (
            'continues_vertical', 'continues_horizontal', 'contains_table',
            'footnote_ref', 'modifies_scope', 'occludes',
            'callout_targets', 'reads_before', 'caption_for'
        )
    ),
    method digest NOT NULL,
    confidence_bps smallint NOT NULL DEFAULT 10000 CHECK (confidence_bps BETWEEN 0 AND 10000),
    evidence jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(evidence) = 'object'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (snap, src_node_id, dst_node_id, relation, method),
    CONSTRAINT no_self_loop CHECK (src_node_id <> dst_node_id),
    FOREIGN KEY (snap, src_node_id) REFERENCES fs.lib_ir_node(snap, node_id),
    FOREIGN KEY (snap, dst_node_id) REFERENCES fs.lib_ir_node(snap, node_id)
) PARTITION BY HASH (snap);

DO $$
DECLARE i integer;
BEGIN
    FOR i IN 0..15 LOOP
        EXECUTE format(
            'CREATE TABLE fs.lib_ir_edge_p%s PARTITION OF fs.lib_ir_edge FOR VALUES WITH (MODULUS 16, REMAINDER %s) WITH (fillfactor = 100)',
            lpad(i::text, 2, '0'), i
        );
    END LOOP;
END $$;

CREATE INDEX lib_ir_edge_dst_rel_idx ON fs.lib_ir_edge (snap, dst_node_id, relation);

-- 3. Append-only multi-layer overlays anchored to immutable address/1.
CREATE TABLE fs.lib_ir_overlay (
    snap ident NOT NULL REFERENCES fs.lib_snapshot(snap),
    overlay_id uuid NOT NULL DEFAULT uuidv7(),
    part ident NOT NULL,
    anchor_ref ident NOT NULL,
    selector_hash digest NOT NULL,
    address jsonb NOT NULL CHECK (jsonb_typeof(address) = 'object' AND (address->>'v')::int = 1),
    layer text NOT NULL CHECK (
        layer IN (
            'native_text', 'ocr_tesseract', 'ocr_paddle',
            'vlm_local', 'vlm_external', 'decimal_critic',
            'human_verified', 'revoked'
        )
    ),
    layer_flags text[] NOT NULL DEFAULT ARRAY[]::text[],
    value_state text NOT NULL CHECK (value_state IN ('zero', 'empty', 'absent', 'gap', 'present')),
    raw_text text,
    canonical_decimal text,
    calibrated_conf_bps smallint NOT NULL CHECK (calibrated_conf_bps BETWEEN 0 AND 10000),
    resolution_status text NOT NULL DEFAULT 'RESOLVED' CHECK (
        resolution_status IN ('RESOLVED', 'DISPUTED_ARITHMETIC', 'CONFIRMED_AUTHOR_ERROR', 'GAP')
    ),
    author_error_flag boolean NOT NULL DEFAULT false,
    reporter ident NOT NULL,
    reviewer ident,
    method digest NOT NULL,
    evidence jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(evidence) = 'object'),
    supersedes_overlay_id uuid,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (snap, overlay_id),
    FOREIGN KEY (snap, part) REFERENCES fs.lib_part(snap, part),
    FOREIGN KEY (snap, anchor_ref) REFERENCES fs.lib_anchor(snap, ref),
    FOREIGN KEY (snap, supersedes_overlay_id) REFERENCES fs.lib_ir_overlay(snap, overlay_id),
    CONSTRAINT overlay_four_states_chk CHECK (
        (value_state = 'zero' AND canonical_decimal = '0')
        OR (value_state = 'empty' AND raw_text = '' AND canonical_decimal IS NULL)
        OR (value_state IN ('absent', 'gap') AND raw_text IS NULL AND canonical_decimal IS NULL)
        OR (value_state = 'present' AND (raw_text IS NOT NULL OR canonical_decimal IS NOT NULL))
    ),
    CONSTRAINT overlay_human_reviewer_chk CHECK (
        layer <> 'human_verified' OR (reviewer IS NOT NULL AND reporter <> reviewer)
    ),
    CONSTRAINT overlay_author_error_chk CHECK (
        (NOT author_error_flag AND resolution_status <> 'CONFIRMED_AUTHOR_ERROR')
        OR (
            author_error_flag
            AND resolution_status = 'CONFIRMED_AUTHOR_ERROR'
            AND layer = 'human_verified'
            AND reviewer IS NOT NULL
            AND reporter <> reviewer
        )
    ),
    CONSTRAINT overlay_gap_status_chk CHECK (
        value_state <> 'gap' OR resolution_status = 'GAP'
    ),
    CONSTRAINT overlay_critic_no_number_mutation_chk CHECK (
        layer <> 'decimal_critic'
        OR resolution_status IN ('RESOLVED', 'DISPUTED_ARITHMETIC', 'GAP')
    )
) PARTITION BY HASH (snap);

DO $$
DECLARE i integer;
BEGIN
    FOR i IN 0..15 LOOP
        EXECUTE format(
            'CREATE TABLE fs.lib_ir_overlay_p%s PARTITION OF fs.lib_ir_overlay FOR VALUES WITH (MODULUS 16, REMAINDER %s) WITH (fillfactor = 95)',
            lpad(i::text, 2, '0'), i
        );
    END LOOP;
END $$;

CREATE TRIGGER immutable
    BEFORE UPDATE OR DELETE ON fs.lib_ir_overlay
    FOR EACH ROW EXECUTE FUNCTION fs.protect();

CREATE INDEX lib_ir_overlay_lookup_idx
    ON fs.lib_ir_overlay (snap, anchor_ref, selector_hash, overlay_id DESC);
CREATE INDEX lib_ir_overlay_part_layer_idx
    ON fs.lib_ir_overlay (snap, part, layer);

-- 4. External raster and oversized payload references pointing to lib_blob.
CREATE TABLE fs.lib_ir_raster_ref (
    snap ident NOT NULL REFERENCES fs.lib_snapshot(snap),
    raster_id uuid NOT NULL DEFAULT uuidv7(),
    part ident NOT NULL,
    anchor_ref ident NOT NULL,
    blob_sha digest NOT NULL REFERENCES fs.lib_blob(sha),
    media_type text NOT NULL CHECK (
        media_type IN ('image/png', 'image/webp', 'application/zstd', 'application/json+zstd')
    ),
    raw_bytes bigint NOT NULL CHECK (raw_bytes > 0),
    width_px integer CHECK (width_px IS NULL OR width_px > 0),
    height_px integer CHECK (height_px IS NULL OR height_px > 0),
    dpi smallint CHECK (dpi IS NULL OR dpi BETWEEN 36 AND 1200),
    affine_pdf_to_px numeric[] CHECK (affine_pdf_to_px IS NULL OR cardinality(affine_pdf_to_px) = 6),
    affine_err_mpt integer NOT NULL DEFAULT 0 CHECK (affine_err_mpt BETWEEN 0 AND 510),
    storage_volume ident NOT NULL DEFAULT 'lib_blob',
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(metadata) = 'object'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (snap, raster_id),
    UNIQUE (snap, part, anchor_ref, blob_sha),
    FOREIGN KEY (snap, part) REFERENCES fs.lib_part(snap, part),
    FOREIGN KEY (snap, anchor_ref) REFERENCES fs.lib_anchor(snap, ref)
) PARTITION BY HASH (snap);

DO $$
DECLARE i integer;
BEGIN
    FOR i IN 0..15 LOOP
        EXECUTE format(
            'CREATE TABLE fs.lib_ir_raster_ref_p%s PARTITION OF fs.lib_ir_raster_ref FOR VALUES WITH (MODULUS 16, REMAINDER %s) WITH (fillfactor = 100)',
            lpad(i::text, 2, '0'), i
        );
    END LOOP;
END $$;

CREATE INDEX lib_ir_raster_ref_blob_idx ON fs.lib_ir_raster_ref (blob_sha);

-- 5. Page structural summary blobs and epoch tracking for incremental early cutoff.
CREATE TABLE fs.lib_summary_blob (
    summary_sha digest PRIMARY KEY,
    schema_v smallint NOT NULL DEFAULT 1 CHECK (schema_v >= 1),
    raw_size integer NOT NULL CHECK (raw_size BETWEEN 1 AND 1048576),
    codec text NOT NULL CHECK (codec IN ('zstd1', 'json1')),
    body bytea NOT NULL CHECK (octet_length(body) BETWEEN 1 AND 1100000),
    packed_sha digest NOT NULL,
    CHECK (sha256(body) = packed_sha),
    CHECK (
        codec = 'zstd1'
        OR (raw_size <= 2000 AND raw_size = octet_length(body) AND summary_sha = packed_sha)
    )
) WITH (fillfactor = 100);

ALTER TABLE fs.lib_summary_blob ALTER COLUMN body SET STORAGE EXTERNAL;

CREATE TABLE fs.lib_page_summary (
    snap ident NOT NULL REFERENCES fs.lib_snapshot(snap),
    part ident NOT NULL,
    page_no integer NOT NULL CHECK (page_no >= 1),
    summary_sha digest NOT NULL REFERENCES fs.lib_summary_blob(summary_sha),
    input_fingerprint digest NOT NULL,
    verified_epoch bigint NOT NULL CHECK (verified_epoch >= 1),
    changed_epoch bigint NOT NULL CHECK (changed_epoch >= 1 AND changed_epoch <= verified_epoch),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (snap, part, page_no),
    FOREIGN KEY (snap, part) REFERENCES fs.lib_part(snap, part)
) WITH (fillfactor = 95);

CREATE INDEX lib_page_summary_changed_idx ON fs.lib_page_summary (snap, changed_epoch DESC);

-- 6. Covering indexes for structural/alignment link traversal.
CREATE INDEX lib_link_src_rel_cov_idx
    ON fs.lib_link (src, relation, a) INCLUDE (dst, b, method, certainty);
CREATE INDEX lib_link_dst_rel_cov_idx
    ON fs.lib_link (dst, relation, b) INCLUDE (src, a, method, certainty);

-- 7. Hybrid search extensions: dict_int (ABSVAL=true), fs.ru_tech, tech codes & SI numerics.
CREATE EXTENSION IF NOT EXISTS dict_int SCHEMA fs;
CREATE TEXT SEARCH DICTIONARY fs.fs_intdict_abs (
    TEMPLATE = fs.intdict_template,
    ABSVAL = true
);
CREATE TEXT SEARCH CONFIGURATION fs.ru_tech (COPY = fs.ru_unaccent);
ALTER TEXT SEARCH CONFIGURATION fs.ru_tech
    ALTER MAPPING FOR int, uint WITH fs.fs_intdict_abs;

CREATE TABLE fs.srch_entry_tech_ext (
    gen bigint NOT NULL,
    snap ident NOT NULL,
    ref ident NOT NULL,
    fragment integer NOT NULL CHECK (fragment >= 0),
    confusable_key text NOT NULL CHECK (octet_length(confusable_key) <= 32768),
    trgm_norm text GENERATED ALWAYS AS (fs.trgm_key(confusable_key)) STORED,
    code_tokens text[] NOT NULL DEFAULT ARRAY[]::text[],
    ts_ru_tech tsvector GENERATED ALWAYS AS (
        to_tsvector('fs.ru_tech'::regconfig, confusable_key)
    ) STORED,
    PRIMARY KEY (gen, snap, ref, fragment),
    FOREIGN KEY (gen, snap, ref, fragment) REFERENCES fs.srch_entry(gen, snap, ref, fragment)
) WITH (fillfactor = 100);

CREATE INDEX srch_entry_tech_codes_gin
    ON fs.srch_entry_tech_ext USING gin (code_tokens) WITH (fastupdate = off);
CREATE INDEX srch_entry_tech_trgm_gin
    ON fs.srch_entry_tech_ext USING gin (trgm_norm fs.gin_trgm_ops)
    WITH (fastupdate = off);
CREATE INDEX srch_entry_tech_fts_gin
    ON fs.srch_entry_tech_ext USING gin (ts_ru_tech) WITH (fastupdate = off);

CREATE TRIGGER staging
    BEFORE INSERT ON fs.srch_entry_tech_ext
    FOR EACH ROW EXECUTE FUNCTION fs.staging_only();

CREATE TABLE fs.srch_number_si_ext (
    gen bigint NOT NULL,
    snap ident NOT NULL,
    ref ident NOT NULL,
    fragment integer NOT NULL CHECK (fragment >= 0),
    ordinal integer NOT NULL CHECK (ordinal >= 0),
    si_dimension text NOT NULL CHECK (
        si_dimension IN (
            'length', 'area', 'volume', 'mass', 'time',
            'power', 'voltage', 'current', 'pressure',
            'temperature', 'dimensionless'
        )
    ),
    si_value numeric NOT NULL,
    si_range_low numeric NOT NULL,
    si_range_high numeric NOT NULL,
    si_scale_factor numeric NOT NULL CHECK (si_scale_factor > 0),
    dim_tuple_si numeric[] CHECK (
        dim_tuple_si IS NULL OR cardinality(dim_tuple_si) BETWEEN 2 AND 6
    ),
    PRIMARY KEY (gen, snap, ref, fragment, ordinal),
    FOREIGN KEY (gen, snap, ref, fragment, ordinal)
        REFERENCES fs.srch_observation_number(gen, snap, ref, fragment, ordinal),
    CHECK (si_range_low <= si_value AND si_value <= si_range_high)
) WITH (fillfactor = 100);

CREATE INDEX srch_number_si_val_idx
    ON fs.srch_number_si_ext (gen, si_dimension, si_value, snap, ref);
CREATE INDEX srch_number_si_range_idx
    ON fs.srch_number_si_ext (gen, si_dimension, si_range_low, si_range_high);

CREATE TRIGGER staging
    BEFORE INSERT ON fs.srch_number_si_ext
    FOR EACH ROW EXECUTE FUNCTION fs.staging_only();

-- 8. Tune lib_block storage/TOAST autovacuum and enforce write policies on new rows.
ALTER TABLE fs.lib_block SET (
    fillfactor = 100,
    toast.autovacuum_vacuum_scale_factor = 0.02,
    toast.autovacuum_vacuum_cost_limit = 2000,
    autovacuum_parallel_workers = 2
);

ALTER TABLE fs.lib_block
    ADD CONSTRAINT lib_block_no_new_png1 CHECK (codec <> 'png1') NOT VALID;
ALTER TABLE fs.lib_block
    ADD CONSTRAINT lib_block_json1_inline_limit CHECK (codec <> 'json1' OR raw_size <= 2000) NOT VALID;

-- 9. Recognize out-of-line lib_ir_raster_ref alongside legacy png1 blocks.
CREATE OR REPLACE FUNCTION fs.pin_build() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE h digest;
BEGIN
    PERFORM fs.gate_lock_global_shared();
    PERFORM FROM fs.lib_gate WHERE ready; PERFORM fs.demand(FOUND, 'closed');
    SELECT r.sha INTO STRICT h FROM fs.lib_revision r JOIN fs.lib_blob b USING(sha) WHERE r.rev = NEW.rev FOR SHARE OF b;
    PERFORM fs.demand(fs.path_ok(NEW.rev) AND (EXISTS(SELECT FROM fs.lib_replica WHERE sha = h AND state = 'held')
      OR EXISTS(SELECT FROM fs.lib_head d JOIN fs.lib_block b USING(snap) WHERE d.rev = NEW.rev AND b.codec = 'png1')
      OR EXISTS(SELECT FROM fs.lib_head d JOIN fs.lib_ir_raster_ref rr USING(snap) WHERE d.rev = NEW.rev)), 'no basis');
    RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION fs.arm_retirement(e bigint, pol digest, t ident, st ident, obj ident, v ident, p digest, floor_id text DEFAULT 'reparse_original')
RETURNS boolean LANGUAGE plpgsql AS $$
DECLARE x fs.lib_replica; at_time timestamptz;
BEGIN
    PERFORM fs.gate_lock_global_shared();
    PERFORM FROM fs.lib_gate WHERE ready AND epoch = e AND policy_sha = pol;
    PERFORM fs.demand(FOUND, 'stale policy');
    PERFORM FROM fs.lib_blob WHERE sha = (SELECT sha FROM fs.lib_replica WHERE (store, object_id, ver) = (st, obj, v)) FOR UPDATE;
    IF EXISTS(SELECT FROM fs.pol_retirement WHERE ticket = t) THEN
      PERFORM fs.demand(EXISTS(SELECT FROM fs.pol_retirement WHERE ticket = t AND decision = p AND recovery_floor = floor_id AND
         (store, object_id, ver, policy_sha, epoch) = (st, obj, v, pol, e)), 'ticket conflict');
      RETURN false;
    END IF;
    SELECT * INTO STRICT x FROM fs.lib_replica WHERE (store, object_id, ver) = (st, obj, v) FOR UPDATE;
    at_time := clock_timestamp();
    PERFORM fs.demand(x.kind = 'managed' AND x.state = 'held' AND x.retain_to <= at_time, 'protected replica');
    PERFORM fs.demand(NOT EXISTS(SELECT FROM fs.pol_original_hold WHERE sha = x.sha AND released IS NULL), 'held');
    PERFORM fs.demand(NOT EXISTS(SELECT FROM fs.lib_revision r JOIN fs.lib_snapshot s USING(rev)
     WHERE r.sha = x.sha AND (s.state = 'building' OR EXISTS(SELECT FROM fs.wrk_job j WHERE j.snap = s.snap
       AND j.state IN ('leased', 'reconcile')))), 'active work');
    IF floor_id = 'orphan' THEN
      PERFORM fs.demand(NOT EXISTS(SELECT FROM fs.lib_revision WHERE sha = x.sha)
       AND EXISTS(SELECT FROM fs.lib_audit WHERE action = 'orphan_verified' AND object_id = t AND proof = p AND epoch = e
        AND decision = 'detached'), 'not orphan');
    ELSE
    PERFORM fs.demand(EXISTS(SELECT FROM fs.lib_revision WHERE sha = x.sha)
     AND NOT EXISTS(SELECT FROM fs.lib_revision r
       LEFT JOIN fs.lib_head h ON h.rev = r.rev LEFT JOIN fs.lib_snapshot s ON s.snap = h.snap
       LEFT JOIN fs.lib_acquisition a ON a.rev = r.rev
       LEFT JOIN fs.pol_release_vote z ON z.source = a.source AND z.delivery_key = a.delivery_key
         AND z.withdrawn IS NULL AND z.epoch = e AND z.policy_sha = pol AND z.head_snap = h.snap
         AND z.eligible_at <= at_time AND at_time < z.expires
       WHERE r.sha = x.sha AND (r.retain_to > at_time OR a.retain_to > at_time OR z.proof IS NULL OR s.state IS DISTINCT FROM 'sealed'
         OR s.inventory IS DISTINCT FROM 'complete'
         OR EXISTS(SELECT FROM fs.lib_part b WHERE b.snap = s.snap AND b.state = 'gap')
         OR EXISTS(SELECT FROM fs.pol_finding f JOIN fs.lib_snapshot u ON u.snap = f.snap WHERE u.rev = r.rev
              AND f.state IN ('open', 'checking', 'blocked')))), 'incomplete release');
    PERFORM fs.demand((floor_id = 'reparse_original' AND EXISTS(SELECT FROM fs.lib_replica y WHERE y.sha = x.sha
      AND (y.store, y.object_id, y.ver) <> (st, obj, v) AND y.state = 'held' AND y.retain_to > at_time))
    OR (floor_id IN ('recheck_layer', 'replay_consumer') AND EXISTS(SELECT FROM fs.pol_version
      WHERE spec = pol AND manifest->>'minimum_recovery' = floor_id)
      AND NOT EXISTS(SELECT FROM fs.lib_revision r JOIN fs.lib_head h USING(rev) WHERE r.sha = x.sha AND
       ((floor_id = 'replay_consumer' AND (NOT EXISTS(SELECT FROM fs.lib_part b WHERE b.snap = h.snap) OR
           EXISTS(SELECT FROM fs.lib_part b WHERE b.snap = h.snap AND b.locator->>'kind' IS DISTINCT FROM 'sheet')))
        OR (floor_id = 'recheck_layer' AND (NOT EXISTS(SELECT FROM fs.lib_part b WHERE b.snap = h.snap AND b.locator->>'kind' = 'page')
          OR EXISTS(SELECT FROM fs.lib_part b WHERE b.snap = h.snap AND b.locator->>'kind' = 'page' AND NOT EXISTS(
             SELECT FROM fs.lib_block l WHERE l.snap = b.snap AND l.part = b.part AND l.codec = 'png1')
            AND NOT EXISTS(
             SELECT FROM fs.lib_ir_raster_ref rr WHERE rr.snap = b.snap AND rr.part = b.part))))))), 'recovery floor');
    END IF;
    INSERT INTO fs.pol_retirement VALUES(t, st, obj, v, e, pol, p, NULL, floor_id);
    UPDATE fs.lib_replica SET state = 'retiring' WHERE (store, object_id, ver) = (st, obj, v);
    INSERT INTO fs.lib_audit(actor, action, object_id, decision, epoch, proof) VALUES('retention', 'dispose', t, 'armed', e, p);
    RETURN true;
END $$;

-- 10. Narrow helper for registering out-of-line raster blobs without granting broad INSERT on lib_blob.
CREATE FUNCTION fs.register_raster_blob(p_sha digest, p_bytes bigint)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, fs, pg_temp AS $$
BEGIN
    PERFORM fs.demand(p_bytes > 0, 'invalid blob size');
    INSERT INTO fs.lib_blob(sha, bytes) VALUES (p_sha, p_bytes) ON CONFLICT DO NOTHING;
    PERFORM fs.demand(
        EXISTS(SELECT FROM fs.lib_blob WHERE sha = p_sha AND bytes = p_bytes AND NOT blocked),
        'bytes conflict'
    );
END $$;

-- 11. Least-privilege grants (coordinator only; ingress has no access).
GRANT SELECT, INSERT ON
    fs.lib_ir_node,
    fs.lib_ir_edge,
    fs.lib_ir_overlay,
    fs.lib_ir_raster_ref,
    fs.lib_summary_blob,
    fs.srch_entry_tech_ext,
    fs.srch_number_si_ext
TO fs_coordinator;
GRANT SELECT, INSERT, UPDATE ON fs.lib_page_summary TO fs_coordinator;
GRANT EXECUTE ON FUNCTION fs.register_raster_blob(digest, bigint) TO fs_coordinator;
