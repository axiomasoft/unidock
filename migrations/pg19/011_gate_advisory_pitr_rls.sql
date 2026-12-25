-- Domain lib_/pol_/wrk_/hst_/rev_: 3-tier advisory lock hierarchy, PITR guard columns,
-- outbox serialization, FORCE RLS, and security_invoker views.
-- Append-only migration; published 001..010 remain immutable.

ALTER TABLE fs.lib_gate
    ADD COLUMN incarnation_id uuid NOT NULL DEFAULT uuidv7(),
    ADD COLUMN last_timeline_id integer NOT NULL DEFAULT 1 CHECK (last_timeline_id >= 1),
    ADD COLUMN acl_epoch bigint NOT NULL DEFAULT 1 CHECK (acl_epoch >= 1);

CREATE TABLE fs.pol_tenant_gate (
    tenant_seq_id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant ident UNIQUE NOT NULL,
    acl_epoch bigint NOT NULL DEFAULT 1 CHECK (acl_epoch >= 1),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE FUNCTION fs.ensure_tenant_gate(t ident) RETURNS integer
LANGUAGE plpgsql AS $$
DECLARE seq integer;
BEGIN
    SELECT tenant_seq_id INTO seq FROM fs.pol_tenant_gate WHERE tenant = t;
    IF FOUND THEN RETURN seq; END IF;
    INSERT INTO fs.pol_tenant_gate(tenant) VALUES (t)
    ON CONFLICT (tenant) DO NOTHING
    RETURNING tenant_seq_id INTO seq;
    IF seq IS NULL THEN
        SELECT tenant_seq_id INTO STRICT seq FROM fs.pol_tenant_gate WHERE tenant = t;
    END IF;
    RETURN seq;
END $$;

-- Strict lock order under READ COMMITTED: ns=1 (GLOBAL) -> ns=2 (TENANT) -> ns=3 (ROOT_DOC) -> ns=99 (OUTBOX).
CREATE FUNCTION fs.gate_lock_global_shared() RETURNS void
LANGUAGE sql AS $$ SELECT pg_advisory_xact_lock_shared(1, 0) $$;

CREATE FUNCTION fs.gate_lock_global_exclusive() RETURNS void
LANGUAGE sql AS $$ SELECT pg_advisory_xact_lock(1, 0) $$;

CREATE FUNCTION fs.gate_lock_tenant_shared(t_seq integer, striped boolean DEFAULT false) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    IF striped THEN
        PERFORM pg_advisory_xact_lock_shared(2, t_seq * 16 + (pg_backend_pid() % 16));
    ELSE
        PERFORM pg_advisory_xact_lock_shared(2, t_seq);
    END IF;
END $$;

CREATE FUNCTION fs.gate_lock_tenant_exclusive(t_seq integer, striped boolean DEFAULT false) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE slot integer;
BEGIN
    IF striped THEN
        FOR slot IN 0..15 LOOP
            PERFORM pg_advisory_xact_lock(2, t_seq * 16 + slot);
        END LOOP;
    ELSE
        PERFORM pg_advisory_xact_lock(2, t_seq);
    END IF;
END $$;

CREATE FUNCTION fs.gate_lock_doc_shared(tenant_id text, root_doc_id text) RETURNS void
LANGUAGE sql AS $$ SELECT pg_advisory_xact_lock_shared(3, hashtext(tenant_id || ':' || root_doc_id)) $$;

CREATE FUNCTION fs.gate_lock_doc_exclusive(tenant_id text, root_doc_id text) RETURNS void
LANGUAGE sql AS $$ SELECT pg_advisory_xact_lock(3, hashtext(tenant_id || ':' || root_doc_id)) $$;

CREATE FUNCTION fs.gate_lock_outbox() RETURNS void
LANGUAGE sql AS $$ SELECT pg_advisory_xact_lock(99, 0) $$;

-- Serialize all wrk_event inserts on ns=99 so uuidv7() order matches COMMIT visibility.
CREATE FUNCTION fs.wrk_event_outbox_lock() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM fs.gate_lock_outbox();
    RETURN NULL;
END $$;

CREATE TRIGGER wrk_event_serialize_outbox
    BEFORE INSERT ON fs.wrk_event
    FOR EACH STATEMENT EXECUTE FUNCTION fs.wrk_event_outbox_lock();

-- PITR fail-closed helpers (pg_control_checkpoint wrapped narrowly via SECURITY DEFINER).
CREATE FUNCTION fs.current_timeline_id() RETURNS integer
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    SELECT timeline_id::integer FROM pg_catalog.pg_control_checkpoint()
$$;

CREATE FUNCTION fs.close_gate_pitr(why ident) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM fs.gate_lock_global_exclusive();
    UPDATE fs.lib_gate SET ready = false WHERE singleton;
    INSERT INTO fs.lib_audit(actor, action, object_id, decision, epoch)
    SELECT 'pitr_guard', 'pitr_halt', why, 'closed', epoch FROM fs.lib_gate;
END $$;

CREATE FUNCTION fs.record_timeline(tl integer) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM fs.demand(tl >= 1, 'bad timeline');
    PERFORM fs.gate_lock_global_exclusive();
    UPDATE fs.lib_gate SET last_timeline_id = tl WHERE singleton AND tl >= last_timeline_id;
END $$;

-- Replace singleton lib_gate FOR SHARE / FOR UPDATE with advisory locks (zero MultiXact on reads).
CREATE OR REPLACE FUNCTION fs.guard(e bigint) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    PERFORM fs.gate_lock_global_shared();
    PERFORM FROM fs.lib_gate WHERE singleton AND ready AND epoch = e;
    PERFORM fs.demand(FOUND, 'stale policy');
END $$;

CREATE OR REPLACE FUNCTION fs.pin_build() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE h digest;
BEGIN
    PERFORM fs.gate_lock_global_shared();
    PERFORM FROM fs.lib_gate WHERE ready; PERFORM fs.demand(FOUND, 'closed');
    SELECT r.sha INTO STRICT h FROM fs.lib_revision r JOIN fs.lib_blob b USING(sha) WHERE r.rev = NEW.rev FOR SHARE OF b;
    PERFORM fs.demand(fs.path_ok(NEW.rev) AND (EXISTS(SELECT FROM fs.lib_replica WHERE sha = h AND state = 'held')
      OR EXISTS(SELECT FROM fs.lib_head d JOIN fs.lib_block b USING(snap) WHERE d.rev = NEW.rev AND b.codec = 'png1')), 'no basis');
    RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION fs.clean_basis() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM fs.gate_lock_global_shared();
    PERFORM FROM fs.lib_gate WHERE ready;
    PERFORM fs.demand(FOUND AND NOT EXISTS(SELECT FROM fs.invalid_output i WHERE i.snap = NEW.snap
        AND i.node IN ('*', NEW.basis, NEW.result)), 'tainted input');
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
             SELECT FROM fs.lib_block l WHERE l.snap = b.snap AND l.part = b.part AND l.codec = 'png1'))))))), 'recovery floor');
    END IF;
    INSERT INTO fs.pol_retirement VALUES(t, st, obj, v, e, pol, p, NULL, floor_id);
    UPDATE fs.lib_replica SET state = 'retiring' WHERE (store, object_id, ver) = (st, obj, v);
    INSERT INTO fs.lib_audit(actor, action, object_id, decision, epoch, proof) VALUES('retention', 'dispose', t, 'armed', e, p);
    RETURN true;
END $$;

CREATE OR REPLACE FUNCTION fs.finish_retirement(t ident, p digest) RETURNS void LANGUAGE plpgsql AS $$
DECLARE x fs.pol_retirement;
BEGIN
    PERFORM fs.gate_lock_global_exclusive();
    SELECT * INTO STRICT x FROM fs.pol_retirement WHERE ticket = t FOR UPDATE;
    IF x.completed IS NOT NULL THEN PERFORM fs.demand(x.completed = p, 'proof conflict'); RETURN; END IF;
    UPDATE fs.pol_retirement SET completed = p WHERE ticket = t;
    UPDATE fs.lib_replica SET state = 'removed' WHERE (store, object_id, ver) = (x.store, x.object_id, x.ver) AND state = 'retiring';
    PERFORM fs.demand(FOUND, 'unexpected state');
END $$;

CREATE OR REPLACE FUNCTION fs.report_issue(e bigint, k ident, who ident, cmd ident, s ident, node_id ident, category text, p digest)
RETURNS ident LANGUAGE plpgsql AS $$
DECLARE x fs.pol_finding;
BEGIN
    PERFORM fs.gate_lock_global_exclusive();
    PERFORM FROM fs.lib_gate WHERE ready AND epoch = e;
    PERFORM fs.demand(FOUND, 'stale policy');
    PERFORM fs.demand(EXISTS(SELECT FROM fs.lib_snapshot WHERE snap = s AND state = 'sealed' AND fs.path_ok(rev)), 'denied');
    SELECT * INTO x FROM fs.pol_finding WHERE reporter = who AND command = cmd;
    IF FOUND THEN
      PERFORM fs.demand((x.snap, x.root, x.kind, x.proof) = (s, node_id, category, p), 'issue conflict');
      RETURN x.issue;
    END IF;
    INSERT INTO fs.pol_finding VALUES(k, who, cmd, s, node_id, category, p, 'open', NULL, NULL);
    WITH RECURSIVE reach(n) AS (
     SELECT node_id::text COLLATE "C" UNION
     SELECT d.result::text COLLATE "C" FROM fs.pol_influence d JOIN reach z ON z.n = d.basis WHERE d.snap = s)
    INSERT INTO fs.pol_affected_node SELECT k, n FROM reach UNION
    SELECT k, '*' WHERE node_id = '*' OR NOT EXISTS(SELECT FROM fs.pol_influence WHERE snap = s AND basis = node_id);
    UPDATE fs.lib_gate SET catalog_epoch = catalog_epoch + 1;
    PERFORM fs.quality_event(k, p);
    RETURN k;
END $$;

CREATE OR REPLACE FUNCTION fs.resolve_issue(e bigint, k ident, final_state text, next_s ident, p digest) RETURNS void LANGUAGE plpgsql AS $$
DECLARE x fs.pol_finding; r ident;
BEGIN
    PERFORM fs.gate_lock_global_exclusive();
    PERFORM FROM fs.lib_gate WHERE ready AND epoch = e;
    PERFORM fs.demand(FOUND, 'stale policy');
    SELECT * INTO STRICT x FROM fs.pol_finding WHERE issue = k FOR UPDATE;
    IF x.state IN ('fixed', 'dismissed') THEN
      PERFORM fs.demand((x.state, x.replacement, x.resolution) IS NOT DISTINCT FROM
       (final_state, next_s, p), 'resolution conflict'); RETURN;
    END IF;
    PERFORM fs.demand(final_state IN ('fixed', 'dismissed', 'checking', 'blocked'), 'bad transition');
    SELECT rev INTO STRICT r FROM fs.lib_snapshot WHERE snap = x.snap;
    IF x.kind IN ('reader', 'ocr') AND final_state = 'fixed' THEN
     PERFORM fs.demand(next_s <> x.snap AND EXISTS(SELECT FROM fs.lib_snapshot s WHERE s.snap = next_s AND s.rev = r
      AND s.inventory = 'complete' AND s.state = 'sealed' AND NOT EXISTS
       (SELECT FROM fs.lib_part b WHERE b.snap = s.snap AND b.state = 'gap')), 'unverified replacement');
     PERFORM fs.demand(NOT EXISTS(SELECT FROM fs.pol_finding f WHERE f.snap IN (x.snap, next_s) AND f.issue <> k
          AND f.kind <> 'consumer' AND f.state IN ('open', 'checking', 'blocked')), 'other finding');
     IF EXISTS(SELECT FROM fs.lib_head WHERE rev = r AND snap = x.snap) THEN PERFORM fs.promote(e, r, next_s, x.snap);
     ELSE PERFORM fs.demand(EXISTS(SELECT FROM fs.lib_head WHERE rev = r AND snap = next_s), 'historical replacement'); END IF;
    ELSE
     PERFORM fs.demand(next_s IS NULL AND (final_state <> 'fixed' OR x.kind IN ('consumer', 'analysis')), 'requires reclassification');
    END IF;
    UPDATE fs.pol_finding SET state = final_state, replacement = next_s,
     resolution = CASE WHEN final_state IN ('fixed', 'dismissed') THEN p END WHERE issue = k;
    UPDATE fs.lib_gate SET catalog_epoch = catalog_epoch + 1;
    PERFORM fs.quality_event(k, p);
END $$;

CREATE OR REPLACE FUNCTION fs.resolve_layers(e bigint, s ident, ids ident[], next_s ident, p digest)
RETURNS void LANGUAGE plpgsql AS $$
DECLARE r ident; k ident;
BEGIN
    PERFORM fs.gate_lock_global_exclusive();
    PERFORM FROM fs.lib_gate WHERE ready AND epoch = e;
    PERFORM fs.demand(FOUND, 'stale policy');
    SELECT rev INTO STRICT r FROM fs.lib_snapshot WHERE snap = s;
    PERFORM fs.demand(cardinality(ids) > 0 AND EXISTS(SELECT FROM fs.pol_finding WHERE issue = ANY(ids) AND kind IN ('reader', 'ocr')) AND cardinality(ids) = (SELECT count(*) FROM fs.pol_finding f
      WHERE f.snap = s AND f.kind IN ('reader', 'ocr', 'analysis') AND f.issue = ANY(ids)), 'bad group');
    IF NOT EXISTS(SELECT FROM fs.pol_finding f WHERE f.issue = ANY(ids)
        AND (f.state, f.replacement, f.resolution) IS DISTINCT FROM ('fixed'::text, next_s, p)) THEN RETURN; END IF;
    PERFORM fs.demand(next_s <> s AND EXISTS(SELECT FROM fs.lib_snapshot n WHERE n.snap = next_s AND n.rev = r
      AND n.inventory = 'complete' AND n.state = 'sealed' AND NOT EXISTS
       (SELECT FROM fs.lib_part b WHERE b.snap = n.snap AND b.state = 'gap')), 'unverified replacement');
    PERFORM fs.demand((SELECT count(*) FROM fs.pol_finding f WHERE f.issue = ANY(ids) AND f.state IN ('open', 'checking', 'blocked')) = cardinality(ids)
       AND NOT EXISTS(SELECT FROM fs.pol_finding f WHERE f.snap IN (s, next_s) AND NOT(f.issue = ANY(ids))
           AND f.kind <> 'consumer' AND f.state IN ('open', 'checking', 'blocked')), 'group changed');
    IF EXISTS(SELECT FROM fs.lib_head WHERE rev = r AND snap = s) THEN PERFORM fs.promote(e, r, next_s, s);
    ELSE PERFORM fs.demand(EXISTS(SELECT FROM fs.lib_head WHERE rev = r AND snap = next_s), 'historical replacement'); END IF;
    UPDATE fs.lib_gate SET catalog_epoch = catalog_epoch + 1;
    FOREACH k IN ARRAY ids LOOP
       UPDATE fs.pol_finding SET state = 'fixed', replacement = next_s, resolution = p WHERE issue = k;
       PERFORM fs.quality_event(k, p);
    END LOOP;
END $$;

CREATE OR REPLACE FUNCTION fs.rollback_policy(
    e bigint, target_pol digest, actor_id ident, w ident, why ident, p digest
) RETURNS bigint LANGUAGE plpgsql AS $$
DECLARE current_pol digest; next_epoch bigint;
BEGIN
    PERFORM fs.gate_lock_global_exclusive();
    SELECT policy_sha INTO current_pol FROM fs.lib_gate WHERE singleton AND ready AND epoch = e;
    PERFORM fs.demand(FOUND, 'stale policy');
    PERFORM fs.demand(EXISTS(SELECT FROM fs.pol_version WHERE spec = target_pol), 'unknown policy');
    next_epoch := e + 1;
    UPDATE fs.lib_gate
    SET epoch = next_epoch,
        catalog_epoch = catalog_epoch + 1,
        acl_epoch = acl_epoch + 1,
        policy_sha = target_pol,
        watermark = w
    WHERE singleton;
    UPDATE fs.pol_release_vote SET withdrawn = p WHERE withdrawn IS NULL;
    INSERT INTO fs.pol_history(action, from_policy, to_policy, from_epoch, to_epoch, actor, reason, proof)
    VALUES ('rollback', current_pol, target_pol, e, next_epoch, actor_id, why, p);
    INSERT INTO fs.lib_audit(actor, action, object_id, decision, epoch, proof)
    VALUES (actor_id, 'policy_rollback', why, 'bumped', next_epoch, p);
    RETURN next_epoch;
END $$;

CREATE OR REPLACE FUNCTION fs.subscribe(e bigint, c ident, v int DEFAULT 1, kinds text[] DEFAULT
    ARRAY['revision.added', 'revision.revoked', 'snapshot.sealed', 'head.promoted', 'run.updated', 'quality.changed'])
RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    PERFORM fs.gate_lock_global_exclusive();
    PERFORM FROM fs.lib_gate WHERE ready AND epoch = e;
    PERFORM fs.demand(FOUND, 'stale policy');
    INSERT INTO fs.wrk_subscriber(consumer, active, wire_version, event_kinds) VALUES(c, true, v, kinds)
    ON CONFLICT(consumer) DO UPDATE SET active = true
    WHERE fs.wrk_subscriber.wire_version = v AND fs.wrk_subscriber.event_kinds = kinds;
    PERFORM fs.demand(FOUND, 'new subscriber required');
END $$;

CREATE OR REPLACE FUNCTION fs.receive(e bigint, origin ident, k ident, fp digest, r ident, d ident, v bigint,
    parent_id ident, idx int, rule ident, h digest, sz bigint, st ident, obj ident, ov ident,
    until_ts timestamptz, proof jsonb, raw_name bytea DEFAULT NULL, mode text DEFAULT 'managed')
RETURNS ident LANGUAGE plpgsql AS $$
DECLARE a fs.lib_acquisition; dep smallint := 0; old fs.lib_revision;
BEGIN
    PERFORM fs.gate_lock_global_exclusive();
    PERFORM fs.gate_lock_doc_exclusive(origin, d);
    PERFORM FROM fs.lib_gate WHERE ready AND epoch = e;
    PERFORM fs.demand(FOUND, 'stale policy');
    SELECT * INTO a FROM fs.lib_acquisition WHERE source = origin AND delivery_key = k;
    IF FOUND THEN
      PERFORM fs.demand(fs.path_ok(a.rev), 'denied');
      PERFORM fs.demand(a.request_sha = fp AND
       EXISTS(SELECT FROM fs.lib_revision WHERE rev = a.rev AND sha = h), 'request conflict');
      RETURN a.rev;
    END IF;
    IF parent_id IS NOT NULL THEN
      PERFORM fs.demand(fs.path_ok(parent_id), 'parent closed');
      SELECT depth + 1 INTO dep FROM fs.lib_revision WHERE rev = parent_id;
    END IF;
    PERFORM fs.demand(until_ts > clock_timestamp(), 'retention');
    INSERT INTO fs.lib_blob(sha, bytes) VALUES(h, sz) ON CONFLICT DO NOTHING;
    PERFORM fs.demand(EXISTS(SELECT FROM fs.lib_blob WHERE sha = h AND bytes = sz AND NOT blocked), 'bytes conflict');
    INSERT INTO fs.lib_replica VALUES(st, obj, ov, h, mode, clock_timestamp(), until_ts, 'held') ON CONFLICT DO NOTHING;
    PERFORM fs.demand(EXISTS(SELECT FROM fs.lib_replica WHERE (store, object_id, ver) = (st, obj, ov) AND sha = h AND
                          state = 'held' AND retain_to >= until_ts), 'replica conflict');
    INSERT INTO fs.lib_document(doc) VALUES(d) ON CONFLICT DO NOTHING;
    SELECT * INTO old FROM fs.lib_revision WHERE doc = d AND version_no = v;
    IF FOUND THEN
     PERFORM fs.demand((old.sha, old.parent, old.entry_no, old.acl, old.name_bytes) IS NOT DISTINCT FROM
      (h, parent_id, idx, rule, raw_name), 'revision conflict');
     r := old.rev;
    ELSE
     INSERT INTO fs.lib_revision(rev, doc, version_no, parent, entry_no, depth, acl, sha, name_bytes, availability, retain_to)
      VALUES(r, d, v, parent_id, idx, dep, rule, h, raw_name, 'held', until_ts);
     UPDATE fs.lib_gate SET catalog_epoch = catalog_epoch + 1;
     INSERT INTO fs.wrk_event(eid, rev, kind, epoch, proof) VALUES(uuidv7()::text, r, 'revision.added', e, fp);
    END IF;
    PERFORM fs.demand(fs.path_ok(r), 'denied');
    INSERT INTO fs.lib_acquisition(source, delivery_key, request_sha, rev, retain_to, source_proof) VALUES(origin, k, fp, r, until_ts, proof);
    RETURN r;
END $$;

CREATE OR REPLACE FUNCTION fs.receive_bound(e bigint, src ident, k ident, fp digest, ty ident, key_id ident, occ ident,
    vk ident, v bigint, chain jsonb, rule ident, h digest, sz bigint, st ident, obj ident, ov ident, until_ts timestamptz)
RETURNS TABLE(doc ident, rev ident, request_sha digest, replica_alive boolean)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, fs, pg_temp AS $$
DECLARE d ident; r ident; prior fs.hst_external_version; ref jsonb; rec fs.lib_acquisition;
BEGIN
    PERFORM fs.gate_lock_global_exclusive();
    PERFORM FROM fs.lib_gate WHERE ready AND epoch = e;
    PERFORM fs.demand(FOUND, 'stale policy');
    SELECT m.doc INTO d FROM fs.hst_external_document m WHERE
      (m.source, m.kind, m.object_key, m.occurrence) = (src, ty, key_id, occ);
    SELECT * INTO rec FROM fs.lib_acquisition a WHERE a.source = src AND a.delivery_key = k;
    IF FOUND THEN PERFORM fs.demand(fs.path_ok(rec.rev), 'denied'); END IF;
    PERFORM fs.demand(jsonb_typeof(chain) = 'array' AND jsonb_array_length(chain) <= 32 AND
      ((occ = 'direct') = (chain = '[]'::jsonb)) AND
      NOT EXISTS(SELECT FROM jsonb_array_elements(chain) x WHERE NOT (x ?& ARRAY['kind', 'id', 'version', 'ordinal', 'inventory'])
       OR (x->>'kind', x->>'id', x->>'version') = (ty, key_id, vk)) AND
      NOT EXISTS(SELECT FROM jsonb_array_elements(chain) x GROUP BY x->>'kind', x->>'id', x->>'version' HAVING count(*) > 1), 'origin');
    d := coalesce(d, uuidv7()::text);
    SELECT * INTO prior FROM fs.hst_external_version m WHERE m.doc = d AND m.version_key = vk;
    IF FOUND THEN
      PERFORM fs.demand(fs.path_ok(prior.rev), 'denied');
      PERFORM fs.demand(prior.origin = chain AND EXISTS(SELECT FROM fs.lib_revision b JOIN fs.lib_blob z USING(sha)
       WHERE b.rev = prior.rev AND (b.version_no, b.acl, b.sha, z.bytes) = (v, rule, h, sz)), 'version conflict');
    ELSE
      PERFORM fs.demand(rec.rev IS NULL AND NOT EXISTS(SELECT FROM fs.lib_revision b WHERE b.doc = d AND b.version_no = v), 'version conflict');
    END IF;
    ref := jsonb_build_array(ty, key_id, occ, vk);
    r := fs.receive(e, src, k, fp, uuidv7()::text, d, v, NULL, NULL, rule, h, sz, st, obj, ov, until_ts, jsonb_build_object('ref', ref));
    IF prior.rev IS NULL THEN
      INSERT INTO fs.hst_external_document VALUES(src, ty, key_id, occ, d) ON CONFLICT DO NOTHING;
      INSERT INTO fs.hst_external_version VALUES(d, vk, chain, r);
    ELSE PERFORM fs.demand(prior.rev = r, 'binding conflict'); END IF;
    RETURN QUERY SELECT * FROM fs.host_status(e, src, k, fp);
END $$;

CREATE OR REPLACE FUNCTION fs.revoke_path(e bigint, r ident, actor_id ident, w ident, p digest) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    PERFORM fs.gate_lock_global_exclusive();
    PERFORM FROM fs.lib_gate WHERE epoch = e;
    PERFORM fs.demand(FOUND, 'stale policy');
    UPDATE fs.lib_revision SET revoked = true WHERE rev = r AND NOT revoked;
    IF NOT FOUND THEN PERFORM fs.demand(EXISTS(SELECT FROM fs.lib_revision WHERE rev = r), 'missing'); RETURN; END IF;
    UPDATE fs.lib_gate SET epoch = e + 1, watermark = w, catalog_epoch = catalog_epoch + 1, acl_epoch = acl_epoch + 1;
    INSERT INTO fs.lib_audit(actor, action, object_id, decision, epoch, proof) VALUES(actor_id, 'revoke', r, 'closed', e + 1, p);
    INSERT INTO fs.wrk_event(eid, rev, kind, epoch, proof) VALUES(uuidv7()::text, r, 'revision.revoked', e + 1, p);
END $$;

CREATE OR REPLACE FUNCTION fs.promote(e bigint, r ident, s ident, previous ident) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    PERFORM fs.gate_lock_global_exclusive();
    PERFORM FROM fs.lib_gate WHERE ready AND epoch = e;
    PERFORM fs.demand(FOUND AND fs.path_ok(r) AND EXISTS(SELECT FROM fs.lib_snapshot WHERE snap = s AND rev = r AND state = 'sealed'), 'denied');
    IF EXISTS(SELECT FROM fs.lib_head WHERE rev = r AND snap = s) THEN RETURN; END IF;
    PERFORM fs.demand((SELECT snap FROM fs.lib_head WHERE rev = r) IS NOT DISTINCT FROM previous, 'changed');
    INSERT INTO fs.lib_head VALUES(r, s) ON CONFLICT(rev) DO UPDATE SET snap = excluded.snap;
    UPDATE fs.lib_gate SET catalog_epoch = catalog_epoch + 1;
    INSERT INTO fs.wrk_event(eid, rev, snap, kind, epoch, proof, head_generation)
     SELECT uuidv7()::text, r, s, 'head.promoted', e, manifest, (SELECT catalog_epoch FROM fs.lib_gate) FROM fs.lib_snapshot WHERE snap = s;
END $$;

CREATE OR REPLACE FUNCTION fs.tag_set(e bigint, d ident, r ident, ns ident, t ident, a ident, vis text, k ident, on_off boolean)
RETURNS bigint LANGUAGE plpgsql AS $$
DECLARE prior fs.lib_tag;
BEGIN
    PERFORM fs.gate_lock_global_exclusive();
    PERFORM FROM fs.lib_gate WHERE ready AND epoch = e;
    PERFORM fs.demand(FOUND AND (r IS NULL OR fs.path_ok(r)) AND EXISTS(SELECT FROM fs.lib_document WHERE doc = d AND NOT revoked), 'denied');
    SELECT * INTO prior FROM fs.lib_tag WHERE command = k;
    IF FOUND THEN
     PERFORM fs.demand((prior.doc, prior.rev, prior.namespace, prior.label, prior.author, prior.visibility, prior.present)
      IS NOT DISTINCT FROM (d, r, ns, t, a, vis, on_off), 'tag conflict'); RETURN prior.seq;
    END IF;
    INSERT INTO fs.lib_tag(doc, rev, namespace, label, author, visibility, command, present) VALUES(d, r, ns, t, a, vis, k, on_off)
     RETURNING * INTO prior;
    UPDATE fs.lib_gate SET catalog_epoch = catalog_epoch + 1;
    RETURN prior.seq;
END $$;

CREATE OR REPLACE FUNCTION fs.cancel_run(e bigint, r ident, who ident, p digest) RETURNS void LANGUAGE plpgsql AS $$
DECLARE a ident;
BEGIN
    PERFORM fs.gate_lock_global_exclusive();
    PERFORM FROM fs.lib_gate WHERE ready AND epoch = e; PERFORM fs.demand(FOUND, 'stale policy');
    UPDATE fs.wrk_run SET state = 'cancelled' WHERE run = r AND state IN ('planning', 'active', 'paused');
    IF NOT FOUND THEN RETURN; END IF;
    UPDATE fs.wrk_job SET state = 'cancelled', worker = NULL, expires = NULL, fence = fence + 1
    WHERE run = r AND state NOT IN ('done', 'cancelled', 'failed');
    FOR a IN SELECT id FROM fs.wrk_attempt JOIN fs.wrk_job USING(job) WHERE run = r AND transport = 'reserved'
    LOOP PERFORM fs.close_bill(a, p, NULL); END LOOP;
    UPDATE fs.wrk_attempt SET funding = 'frozen' WHERE job IN (SELECT job FROM fs.wrk_job WHERE run = r) AND funding = 'held';
    INSERT INTO fs.lib_audit(actor, action, object_id, decision, epoch, proof) VALUES(who, 'cancel_run', r, 'cancelled', e, p);
    INSERT INTO fs.wrk_event(eid, rev, snap, run, kind, epoch, proof)
     SELECT uuidv7()::text, s.rev, s.snap, r, 'run.updated', e, p FROM fs.wrk_run u JOIN fs.lib_snapshot s USING(snap) WHERE u.run = r;
END $$;

CREATE OR REPLACE FUNCTION fs.switch_index(e bigint, g bigint, p digest) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    PERFORM fs.gate_lock_global_exclusive();
    PERFORM FROM fs.lib_gate WHERE ready AND epoch = e; PERFORM fs.demand(FOUND, 'stale policy');
    UPDATE fs.srch_generation SET state = 'published', proof = p WHERE gen = g AND state = 'building'
     AND cut = (SELECT catalog_epoch FROM fs.lib_gate);
    PERFORM fs.demand(FOUND, 'stale index');
    UPDATE fs.srch_generation SET state = 'retired' WHERE gen = (SELECT active_index FROM fs.lib_gate);
    UPDATE fs.lib_gate SET active_index = g;
END $$;

-- FORCE ROW LEVEL SECURITY on tenant-scoped tables (enforced even for table owners when unidock.tenant is set).
ALTER TABLE fs.lib_tenant_blob ENABLE ROW LEVEL SECURITY;
ALTER TABLE fs.lib_tenant_blob FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON fs.lib_tenant_blob
    USING (coalesce(nullif(current_setting('unidock.tenant', true), ''), tenant) = tenant)
    WITH CHECK (coalesce(nullif(current_setting('unidock.tenant', true), ''), tenant) = tenant);

ALTER TABLE fs.pol_tenant_gate ENABLE ROW LEVEL SECURITY;
ALTER TABLE fs.pol_tenant_gate FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON fs.pol_tenant_gate
    USING (coalesce(nullif(current_setting('unidock.tenant', true), ''), tenant) = tenant)
    WITH CHECK (coalesce(nullif(current_setting('unidock.tenant', true), ''), tenant) = tenant);

ALTER TABLE fs.hst_external_document ENABLE ROW LEVEL SECURITY;
ALTER TABLE fs.hst_external_document FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON fs.hst_external_document
    USING (coalesce(nullif(current_setting('unidock.tenant', true), ''), source) = source)
    WITH CHECK (coalesce(nullif(current_setting('unidock.tenant', true), ''), source) = source);

ALTER TABLE fs.lib_acquisition ENABLE ROW LEVEL SECURITY;
ALTER TABLE fs.lib_acquisition FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON fs.lib_acquisition
    USING (coalesce(nullif(current_setting('unidock.tenant', true), ''), source) = source)
    WITH CHECK (coalesce(nullif(current_setting('unidock.tenant', true), ''), source) = source);

-- Switch legacy views to security_invoker = true while preserving coordinator non-access to admin rev_* tables.
ALTER VIEW fs.invalid_output SET (security_invoker = true);
ALTER VIEW fs.host_refs SET (security_invoker = true);

CREATE FUNCTION fs.eligible_amendment_rows()
RETURNS TABLE(issue ident, purpose ident, processor ident, source ident, grant_id ident, expires timestamptz)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, fs, pg_temp AS $$
    SELECT t.issue, t.purpose, t.processor, t.source, t.grant_id, t.expires
    FROM fs.rev_training_permission t JOIN fs.rev_amendment a USING(issue) JOIN fs.pol_finding f USING(issue)
    JOIN fs.rev_review_action d ON d.issue = a.issue AND d.action = 'fixed'
    JOIN fs.rev_reviewer v ON (v.source, v.actor) = (t.source, d.actor)
    WHERE f.state = 'fixed' AND f.reporter <> d.actor
      AND f.kind IN ('reader', 'ocr', 'analysis', 'consumer')
      AND (f.kind <> 'analysis' OR d.details->>'replacement' IS NULL)
      AND (f.kind <> 'consumer' OR (t.purpose = t.source AND t.purpose <> 'general'))
      AND NOT EXISTS(SELECT FROM fs.rev_training_revocation x WHERE x.grant_id = t.grant_id)
      AND NOT EXISTS(SELECT FROM fs.rev_review_action z WHERE z.issue = a.issue AND z.action = 'withdrawn')
      AND NOT EXISTS(
         SELECT FROM fs.wrk_input i JOIN fs.lib_snapshot s USING(snap) JOIN fs.lib_revision r USING(rev)
         LEFT JOIN fs.rev_provenance p ON p.sha = r.sha
         WHERE i.job = a.job AND (p.sha IS NULL OR p.cohort NOT IN ('synthetic', 'development')
           OR NOT fs.path_ok(r.rev) OR EXISTS(SELECT FROM fs.rev_provenance b WHERE b.family = p.family
              AND b.cohort NOT IN ('synthetic', 'development'))))
      AND t.expires > clock_timestamp()
$$;

CREATE OR REPLACE VIEW fs.eligible_amendment WITH (security_invoker = true) AS
    SELECT issue, purpose, processor, source, grant_id, expires
    FROM fs.eligible_amendment_rows();

GRANT SELECT, INSERT, UPDATE ON fs.pol_tenant_gate TO fs_coordinator;
GRANT SELECT, INSERT ON fs.pol_tenant_gate TO fs_binding, fs_standalone;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA fs TO fs_coordinator, fs_binding, fs_standalone;
GRANT EXECUTE ON FUNCTION
    fs.gate_lock_global_shared(),
    fs.gate_lock_global_exclusive(),
    fs.gate_lock_tenant_shared(integer, boolean),
    fs.gate_lock_tenant_exclusive(integer, boolean),
    fs.gate_lock_doc_shared(text, text),
    fs.gate_lock_doc_exclusive(text, text),
    fs.gate_lock_outbox(),
    fs.ensure_tenant_gate(ident),
    fs.wrk_event_outbox_lock()
TO fs_coordinator, fs_binding, fs_standalone;
GRANT EXECUTE ON FUNCTION
    fs.current_timeline_id(),
    fs.close_gate_pitr(ident),
    fs.record_timeline(integer),
    fs.eligible_amendment_rows()
TO fs_coordinator;
