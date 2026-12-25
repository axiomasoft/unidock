-- Pre-alpha schema fs (domain lib_). Deploy only into an empty isolated PostgreSQL 19 UTF8 DB.
BEGIN;
DO $$ BEGIN
 IF current_setting('server_version_num')::int/10000 <> 19 OR current_setting('server_encoding') <> 'UTF8'
 THEN RAISE EXCEPTION 'PostgreSQL 19 UTF8 required'; END IF;
END $$;
CREATE SCHEMA fs;
REVOKE ALL ON SCHEMA fs FROM PUBLIC;
SET LOCAL search_path=fs,pg_catalog,pg_temp;
ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;

CREATE DOMAIN ident AS text COLLATE "C" CHECK (octet_length(VALUE) BETWEEN 1 AND 160);
CREATE DOMAIN digest AS bytea CHECK(octet_length(VALUE)=32);

CREATE TABLE lib_gate (
 singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton), space uuid UNIQUE NOT NULL,
 epoch bigint NOT NULL CHECK(epoch>0), ready boolean NOT NULL DEFAULT false,
 watermark ident NOT NULL, active_index bigint, catalog_epoch bigint NOT NULL DEFAULT 1
);
CREATE TABLE lib_audit (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, ts timestamptz NOT NULL DEFAULT clock_timestamp(),
 actor ident NOT NULL, action ident NOT NULL, object_id ident NOT NULL, decision ident NOT NULL,
 epoch bigint NOT NULL, proof digest
);
CREATE INDEX audit_object ON lib_audit(object_id,ts);
CREATE TABLE lib_blob (
 sha digest PRIMARY KEY, bytes bigint NOT NULL CHECK(bytes>=0), blocked boolean NOT NULL DEFAULT false
);
-- Per-tenant blob isolation preventing Harnik deduplication side-channel across mutually untrusted tenants (D04).
CREATE TABLE lib_tenant_blob (
 tenant ident,
 sha digest,
 bytes bigint NOT NULL CHECK (bytes >= 0),
 blocked boolean NOT NULL DEFAULT false,
 PRIMARY KEY (tenant, sha)
);
CREATE TABLE lib_replica (
 store ident, object_id ident, ver ident, sha digest NOT NULL REFERENCES lib_blob,
 kind text NOT NULL CHECK(kind IN ('managed','pin')), verified_at timestamptz NOT NULL,
 retain_to timestamptz NOT NULL, state text NOT NULL CHECK(state IN ('held','lost','retiring','removed')),
 PRIMARY KEY(store,object_id,ver)
);
CREATE INDEX replica_source ON lib_replica(sha,state);
CREATE TABLE lib_document (doc ident PRIMARY KEY, revoked boolean NOT NULL DEFAULT false);
-- Порядок версии задаётся адаптером. Глубина родителя строго меньше, даже при массовом INSERT.
CREATE TABLE lib_revision (
 rev ident PRIMARY KEY, doc ident NOT NULL REFERENCES lib_document, version_no bigint NOT NULL CHECK(version_no>0),
 parent ident, entry_no integer CHECK(entry_no>=0), depth smallint NOT NULL CHECK(depth BETWEEN 0 AND 32),
 parent_depth smallint GENERATED ALWAYS AS ((depth-1)::smallint) STORED,
 acl ident NOT NULL, sha digest REFERENCES lib_blob, name_bytes bytea, metadata jsonb NOT NULL DEFAULT '{}',
 availability text NOT NULL CHECK(availability IN ('held','missing','opaque','quarantine','excluded')),
 reason ident, revoked boolean NOT NULL DEFAULT false, retain_to timestamptz NOT NULL,
 UNIQUE(doc,version_no), UNIQUE(parent,entry_no), UNIQUE(rev,depth), UNIQUE(rev,doc),
 FOREIGN KEY(parent,parent_depth) REFERENCES lib_revision(rev,depth),
 CHECK((parent IS NULL)=(depth=0) AND (entry_no IS NULL)=(depth=0)),
 CHECK((availability='held' AND sha IS NOT NULL) OR (availability<>'held' AND reason IS NOT NULL))
);
CREATE INDEX rev_by_sha ON lib_revision(sha);
CREATE TABLE lib_acquisition (
 source ident, delivery_key ident, request_sha digest NOT NULL, rev ident NOT NULL REFERENCES lib_revision,
 retain_to timestamptz NOT NULL, received_at timestamptz NOT NULL DEFAULT clock_timestamp(), source_proof jsonb NOT NULL,
 PRIMARY KEY(source,delivery_key)
);
CREATE INDEX acq_rev ON lib_acquisition(rev);
CREATE TABLE lib_tag (
 doc ident NOT NULL REFERENCES lib_document, rev ident, namespace ident NOT NULL, label ident NOT NULL,
 author ident NOT NULL, visibility text NOT NULL CHECK(visibility IN ('private','shared')),
 seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, present boolean NOT NULL,
 command ident UNIQUE NOT NULL, FOREIGN KEY(rev,doc) REFERENCES lib_revision(rev,doc)
);
CREATE INDEX tags ON lib_tag(namespace,label,doc,rev,author,seq DESC);
CREATE TABLE lib_handler (
 spec digest PRIMARY KEY, family ident NOT NULL, version ident NOT NULL,
 kind text NOT NULL CHECK(kind IN ('reader','profile','verifier','source','executor')),
 manifest jsonb NOT NULL CHECK(jsonb_typeof(manifest)='object'),
 status text NOT NULL CHECK(status IN ('staged','enabled','draining','disabled')),
 UNIQUE(family,version)
);
CREATE TABLE lib_snapshot (
 snap ident PRIMARY KEY, rev ident NOT NULL REFERENCES lib_revision, reader digest NOT NULL REFERENCES lib_handler,
 build_key digest UNIQUE NOT NULL, state text NOT NULL CHECK(state IN ('building','sealed','failed')),
 inventory text NOT NULL CHECK(inventory IN ('unknown','partial','complete')),
 expected bigint CHECK(expected>=0), manifest digest, inventory_proof digest, reason ident,
 UNIQUE(snap,rev), CHECK((state='sealed')=(manifest IS NOT NULL)),
 CHECK(state<>'sealed' OR (inventory_proof IS NOT NULL AND
       ((inventory='complete' AND expected IS NOT NULL) OR (inventory='partial' AND reason IS NOT NULL))))
);
CREATE INDEX snapshots ON lib_snapshot(rev,reader);
-- Утверждённая версия чтения для новых запросов. Исторический адрес всегда содержит snap.
CREATE TABLE lib_head (rev ident PRIMARY KEY REFERENCES lib_revision, snap ident NOT NULL,
 FOREIGN KEY(snap,rev) REFERENCES lib_snapshot(snap,rev));
CREATE TABLE lib_part (
 snap ident REFERENCES lib_snapshot, part ident, ordinal bigint NOT NULL CHECK(ordinal>=0),
 locator jsonb NOT NULL CHECK(jsonb_typeof(locator)='object'), acl ident NOT NULL,
 state text NOT NULL CHECK(state IN ('pending','stored','empty','gap')),
 reason ident, blocks integer CHECK(blocks>=0), proof digest,
 PRIMARY KEY(snap,part), UNIQUE(snap,ordinal),
 CHECK(state='pending' OR (blocks IS NOT NULL AND proof IS NOT NULL)),
 CHECK(state<>'stored' OR blocks>0), CHECK(state<>'empty' OR blocks=0),
 CHECK(state NOT IN ('empty','gap') OR reason IS NOT NULL)
);
CREATE TABLE lib_block (
 snap ident, part ident, n integer CHECK(n>=0), codec text NOT NULL CHECK(codec IN ('json1','zstd1','png1')),
 raw_size integer NOT NULL CHECK(raw_size BETWEEN 1 AND 1048576), raw_sha digest NOT NULL,
 packed_sha digest NOT NULL, body bytea NOT NULL CHECK(octet_length(body) BETWEEN 1 AND 1100000),
 bounds jsonb NOT NULL CHECK(jsonb_typeof(bounds)='object'), input_sha digest NOT NULL,
 PRIMARY KEY(snap,part,n), FOREIGN KEY(snap,part) REFERENCES lib_part,
 CHECK(sha256(body)=packed_sha), CHECK(codec='zstd1' OR (raw_sha=packed_sha AND raw_size=octet_length(body)))
);
ALTER TABLE lib_block ALTER COLUMN body SET STORAGE EXTERNAL;
-- Редкие точки входа, включая диапазоны. Селектор внутри диапазона проверяет декодер.
CREATE TABLE lib_anchor (
 snap ident, ref ident, part ident NOT NULL, n integer NOT NULL, locator jsonb NOT NULL,
 PRIMARY KEY(snap,ref), FOREIGN KEY(snap,part,n) REFERENCES lib_block, CHECK(jsonb_typeof(locator)='object')
);
CREATE INDEX block_anchors ON lib_anchor(snap,part,n);
CREATE TABLE lib_link (
 src ident, a ident, dst ident, b ident, relation ident, method digest NOT NULL, certainty numeric,
 PRIMARY KEY(src,a,dst,b,relation,method), FOREIGN KEY(src,a) REFERENCES lib_anchor,
 FOREIGN KEY(dst,b) REFERENCES lib_anchor, CHECK(certainty BETWEEN 0 AND 1)
);
CREATE INDEX links_reverse ON lib_link(dst,b);
CREATE TABLE lib_migration_item (
 batch ident, external_id ident, source_cut ident NOT NULL, origin_hash digest NOT NULL, rev ident REFERENCES lib_revision,
 old_ref ident, new_snap ident, outcome text NOT NULL CHECK(outcome IN
 ('queued','matched','legacy','rebuild','missing','excluded','quarantine','tombstone')),
 evidence digest, PRIMARY KEY(batch,external_id), FOREIGN KEY(new_snap,rev) REFERENCES lib_snapshot(snap,rev),
 CHECK(new_snap IS NULL OR rev IS NOT NULL), CHECK(outcome='queued' OR evidence IS NOT NULL)
);
CREATE TABLE lib_resource_pool (
 pool ident PRIMARY KEY, capacity bigint NOT NULL CHECK(capacity>=0),
 allocated bigint NOT NULL DEFAULT 0 CHECK(allocated BETWEEN 0 AND capacity)
);
CREATE TABLE lib_allocation (
 token ident PRIMARY KEY, pool ident NOT NULL REFERENCES lib_resource_pool, operation ident NOT NULL,
 amount bigint NOT NULL CHECK(amount>0), released_by digest
);
CREATE INDEX live_allocation ON lib_allocation(pool,operation) WHERE released_by IS NULL;

-- Core helpers shared by domain migrations and transactions.
CREATE FUNCTION demand(ok boolean, why text) RETURNS void LANGUAGE plpgsql AS $$
BEGIN IF ok IS NOT TRUE THEN RAISE EXCEPTION '%',why; END IF; END $$;
CREATE FUNCTION protect() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'immutable %',TG_TABLE_NAME; END $$;
CREATE FUNCTION guard(e bigint) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
 PERFORM FROM lib_gate WHERE singleton AND ready AND epoch=e FOR SHARE;
 PERFORM demand(FOUND,'stale policy');
END $$;
-- Локальная часть допуска. Только после guard в READ COMMITTED. Актор, цель и ACL проверяются ещё и хостом.
CREATE FUNCTION path_ok(r ident) RETURNS boolean LANGUAGE sql STABLE AS $$
 WITH RECURSIVE p AS (
  SELECT * FROM lib_revision WHERE rev=r
  UNION ALL SELECT u.* FROM lib_revision u JOIN p ON u.rev=p.parent
 )
 SELECT coalesce(bool_or(p.depth=0) AND bool_and(NOT p.revoked AND NOT d.revoked
   AND p.availability='held' AND b.blocked IS FALSE),false)
 FROM p JOIN lib_document d USING(doc) LEFT JOIN lib_blob b USING(sha)
$$;
COMMIT;
