-- Domain srch_: Russian morphological/trigram/numeric search, partitioned staging, and full scans.
BEGIN;
SET LOCAL search_path=fs,pg_catalog,pg_temp;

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

CREATE TABLE srch_generation (
 gen bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, recipe digest NOT NULL, cut bigint NOT NULL,
 state text NOT NULL CHECK(state IN ('building','published','retired')), proof digest,
 CHECK(state='building' OR proof IS NOT NULL)
);
ALTER TABLE lib_gate ADD FOREIGN KEY(active_index) REFERENCES srch_generation;

CREATE TABLE srch_entry (
 gen bigint REFERENCES srch_generation, snap ident, ref ident, fragment integer CHECK(fragment>=0),
 body text NOT NULL CHECK(octet_length(body)<=32768), mapping jsonb NOT NULL,
 PRIMARY KEY(gen,snap,ref,fragment), FOREIGN KEY(snap,ref) REFERENCES lib_anchor
);
CREATE INDEX terms ON srch_entry USING gin(to_tsvector('simple'::regconfig,body));
CREATE INDEX search_origin ON srch_entry(snap,ref);
-- Case folding is performed on Unicode in Rust even with a C database locale.
CREATE INDEX normalized_terms ON srch_entry USING gin(to_tsvector('simple'::regconfig,mapping->>'normalized'));
CREATE INDEX terms_ru ON srch_entry USING gin (to_tsvector('fs.ru_unaccent'::regconfig, body));
CREATE INDEX terms_trgm ON srch_entry USING gin (trgm_key(body) fs.gin_trgm_ops);

-- Partitioned staging table for generation rebuilds without vacuum bloat.
CREATE TABLE srch_entry_stage (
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
 part_name := 'srch_entry_stage_g' || gen_id::text;
 EXECUTE format(
  'CREATE TABLE IF NOT EXISTS fs.%I PARTITION OF fs.srch_entry_stage FOR VALUES IN (%L)',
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
 part_name := 'srch_entry_stage_g' || gen_id::text;
 EXECUTE format('DROP TABLE IF EXISTS fs.%I', part_name);
END $$;

-- Overlapping windows across adjacent block boundaries inside one part.
CREATE TABLE srch_part_chunk (
 gen bigint REFERENCES srch_generation,
 snap ident NOT NULL,
 part ident NOT NULL,
 chunk_no integer NOT NULL CHECK (chunk_no >= 0),
 anchor_from ident NOT NULL,
 anchor_to ident NOT NULL,
 body text NOT NULL CHECK (octet_length(body) <= 32768),
 source ident NOT NULL,
 PRIMARY KEY (gen, snap, part, chunk_no),
 FOREIGN KEY (snap, part) REFERENCES lib_part,
 FOREIGN KEY (snap, anchor_from) REFERENCES lib_anchor,
 FOREIGN KEY (snap, anchor_to) REFERENCES lib_anchor
);
CREATE INDEX part_chunk_ru ON srch_part_chunk USING gin (to_tsvector('fs.ru_unaccent'::regconfig, body));
CREATE INDEX part_chunk_trgm ON srch_part_chunk USING gin (trgm_key(body) fs.gin_trgm_ops);

-- Normalized numeric values extracted from Russian/international text & dimensions.
CREATE TABLE srch_observation_number (
 gen bigint REFERENCES srch_generation,
 snap ident NOT NULL,
 ref ident NOT NULL,
 fragment integer NOT NULL CHECK (fragment >= 0),
 ordinal integer NOT NULL CHECK (ordinal >= 0),
 raw_lexeme text NOT NULL,
 value numeric NOT NULL,
 unit text,
 dimension_group integer,
 PRIMARY KEY (gen, snap, ref, fragment, ordinal),
 FOREIGN KEY (snap, ref) REFERENCES lib_anchor
);
CREATE INDEX obs_num_value ON srch_observation_number (gen, value, snap, ref);
-- Zero-downtime constraint migration pattern (NOT VALID followed by VALIDATE).
ALTER TABLE srch_observation_number
 ADD CONSTRAINT obs_num_lexeme_len CHECK (char_length(raw_lexeme) BETWEEN 1 AND 128) NOT VALID;
ALTER TABLE srch_observation_number
 VALIDATE CONSTRAINT obs_num_lexeme_len;

-- An empty snapshot and a snapshot absent from a generation are different.
CREATE TABLE srch_index_member (
 gen bigint REFERENCES srch_generation, snap ident REFERENCES lib_snapshot,
 entries bigint NOT NULL CHECK(entries>=0), incomplete boolean NOT NULL,
 proof digest NOT NULL, entry_gen bigint NOT NULL, PRIMARY KEY(gen,snap),
 FOREIGN KEY(entry_gen,snap) REFERENCES srch_index_member(gen,snap)
);

CREATE FUNCTION staging_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 PERFORM FROM srch_generation WHERE gen=NEW.gen AND state='building' FOR SHARE;
 PERFORM demand(FOUND,'generation closed');
 RETURN NEW;
END $$;
CREATE TRIGGER staging BEFORE INSERT ON srch_entry FOR EACH ROW EXECUTE FUNCTION staging_only();
CREATE TRIGGER staging BEFORE INSERT ON srch_index_member FOR EACH ROW EXECUTE FUNCTION staging_only();
CREATE TRIGGER staging BEFORE INSERT ON srch_part_chunk FOR EACH ROW EXECUTE FUNCTION staging_only();
CREATE TRIGGER staging BEFORE INSERT ON srch_observation_number FOR EACH ROW EXECUTE FUNCTION staging_only();

CREATE TABLE srch_cursor (
 token uuid PRIMARY KEY DEFAULT gen_random_uuid(), scope_sha digest NOT NULL,
 query_sha digest NOT NULL, snap ident NOT NULL, ref ident NOT NULL, fragment int NOT NULL,
 expires timestamptz NOT NULL DEFAULT clock_timestamp()+interval '10 minutes'
);
CREATE INDEX cursor_expiry ON srch_cursor(expires);

CREATE TABLE srch_scan (
 scan ident PRIMARY KEY, actor ident NOT NULL, query_sha digest NOT NULL, epoch bigint NOT NULL,
 cut bigint NOT NULL, question_ref ident NOT NULL, scope jsonb NOT NULL,
 state text NOT NULL CHECK(state IN ('building','active','paused','closed','cancelled'))
);
-- Строка уровня редакции обязательна даже без слепка. Для части допускается ровно одна строка.
CREATE TABLE srch_scan_item (
 scan ident REFERENCES srch_scan, pos bigint CHECK(pos>0), rev ident NOT NULL REFERENCES lib_revision,
 snap ident, part ident, state text NOT NULL CHECK(state IN ('pending','read','denied','missing','error')),
 proof digest, reason ident, PRIMARY KEY(scan,pos), UNIQUE NULLS NOT DISTINCT(scan,rev,part),
 FOREIGN KEY(snap,rev) REFERENCES lib_snapshot(snap,rev), FOREIGN KEY(snap,part) REFERENCES lib_part,
 CHECK(part IS NULL OR snap IS NOT NULL), CHECK(state<>'read' OR proof IS NOT NULL),
 CHECK(state IN ('pending','read') OR reason IS NOT NULL)
);
CREATE INDEX todo ON srch_scan_item(scan,pos) WHERE state IN ('pending','error');
-- A prepared contribution is private until srch_scan_item accepts its proof.
CREATE TABLE srch_contribution (
 scan ident, pos bigint, result jsonb NOT NULL, proof digest NOT NULL,
 PRIMARY KEY(scan,pos), FOREIGN KEY(scan,pos) REFERENCES srch_scan_item
);

-- Keep revision rows even when there is no usable snapshot. Hidden
-- parts receive no position. A disputed head only contributes a gap.
CREATE FUNCTION start_scan(e bigint,id ident,who ident,q digest,question ident,
 criteria jsonb,allowed ident[],hidden text[] DEFAULT ARRAY[]::text[]) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
 PERFORM guard(e);
 INSERT INTO srch_scan SELECT id,who,q,e,catalog_epoch,question,criteria,'building' FROM lib_gate;
 INSERT INTO srch_scan_item(scan,pos,rev,snap,part,state,reason)
 SELECT id,row_number() OVER(ORDER BY r.rev,t.ordinal NULLS FIRST),r.rev,h.snap,t.part,
  CASE WHEN h.snap IS NULL THEN 'missing' WHEN NOT readable(h.snap) THEN 'denied' ELSE 'pending' END,
  CASE WHEN r.availability='missing' THEN 'missing'
       WHEN h.snap IS NULL THEN CASE WHEN EXISTS(SELECT FROM lib_snapshot s WHERE s.rev=r.rev AND s.state='building')
            THEN 'building' ELSE 'no_snapshot' END
       WHEN NOT readable(h.snap) THEN 'disputed' END
 FROM lib_revision r JOIN lib_document d USING(doc) LEFT JOIN lib_head h USING(rev)
 CROSS JOIN LATERAL (
    SELECT NULL::ident AS part,NULL::bigint AS ordinal UNION ALL
    SELECT p.part,p.ordinal FROM lib_part p WHERE p.snap=h.snap AND readable(h.snap) AND p.acl='acl'
     AND (p.blocks=0 OR cardinality(hidden)=0 OR EXISTS(
       SELECT FROM lib_anchor a WHERE a.snap=p.snap AND a.part=p.part AND NOT a.ref=ANY(hidden)))
 ) t
 WHERE r.rev=ANY(allowed) AND NOT r.revoked AND NOT d.revoked;
 PERFORM demand((SELECT count(*) FROM srch_scan_item WHERE scan=id AND part IS NULL)=cardinality(allowed),'scope mismatch');
 UPDATE srch_scan SET state='active' WHERE scan=id;
END $$;
COMMIT;
