BEGIN;
SET LOCAL search_path=fs,pg_catalog,pg_temp;
-- An empty snapshot and a snapshot absent from a generation are different.
CREATE TABLE index_member (
 gen bigint REFERENCES generation, snap ident REFERENCES snapshot,
 entries bigint NOT NULL CHECK(entries>=0), incomplete boolean NOT NULL,
 proof digest NOT NULL, entry_gen bigint NOT NULL, PRIMARY KEY(gen,snap),
 FOREIGN KEY(entry_gen,snap) REFERENCES index_member(gen,snap)
);
-- Case folding is performed on Unicode in Rust even with a C database locale.
CREATE INDEX normalized_terms ON search_entry USING gin(to_tsvector('simple'::regconfig,mapping->>'normalized'));
CREATE FUNCTION staging_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 PERFORM FROM generation WHERE gen=NEW.gen AND state='building' FOR SHARE;
 PERFORM demand(FOUND,'generation closed');
 RETURN NEW;
END $$;
CREATE TRIGGER staging BEFORE INSERT ON search_entry FOR EACH ROW EXECUTE FUNCTION staging_only();
CREATE TRIGGER staging BEFORE INSERT ON index_member FOR EACH ROW EXECUTE FUNCTION staging_only();

CREATE TABLE search_cursor (
 token uuid PRIMARY KEY DEFAULT gen_random_uuid(), scope_sha digest NOT NULL,
 query_sha digest NOT NULL, snap ident NOT NULL, ref ident NOT NULL, fragment int NOT NULL,
 expires timestamptz NOT NULL DEFAULT clock_timestamp()+interval '10 minutes'
);
CREATE INDEX cursor_expiry ON search_cursor(expires);
-- A prepared contribution is private until scan_item accepts its proof.
CREATE TABLE contribution (
 scan ident, pos bigint, result jsonb NOT NULL, proof digest NOT NULL,
 PRIMARY KEY(scan,pos), FOREIGN KEY(scan,pos) REFERENCES scan_item
);
GRANT SELECT,INSERT ON index_member,search_cursor,contribution TO fs_coordinator;
GRANT DELETE ON search_cursor TO fs_coordinator;
GRANT EXECUTE ON FUNCTION staging_only TO fs_coordinator;
REVOKE EXECUTE ON FUNCTION staging_only FROM PUBLIC;
-- Keep revision rows even when there is no usable snapshot. Hidden
-- parts receive no position. A disputed head only contributes a gap.
CREATE FUNCTION start_scan(e bigint,id ident,who ident,q digest,question ident,
 criteria jsonb,allowed ident[],hidden text[]) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
 PERFORM guard(e);
 INSERT INTO scan SELECT id,who,q,e,catalog_epoch,question,criteria,'building' FROM gate;
 INSERT INTO scan_item(scan,pos,rev,snap,part,state,reason)
 SELECT id,row_number() OVER(ORDER BY r.rev,t.ordinal NULLS FIRST),r.rev,h.snap,t.part,
  CASE WHEN h.snap IS NULL THEN 'missing' WHEN NOT readable(h.snap) THEN 'denied' ELSE 'pending' END,
  CASE WHEN r.availability='missing' THEN 'missing'
       WHEN h.snap IS NULL THEN CASE WHEN EXISTS(SELECT FROM snapshot s WHERE s.rev=r.rev AND s.state='building')
            THEN 'building' ELSE 'no_snapshot' END
       WHEN NOT readable(h.snap) THEN 'disputed' END
 FROM revision r JOIN document d USING(doc) LEFT JOIN head h USING(rev)
 CROSS JOIN LATERAL (
    SELECT NULL::ident AS part,NULL::bigint AS ordinal UNION ALL
    SELECT p.part,p.ordinal FROM part p WHERE p.snap=h.snap AND readable(h.snap) AND p.acl='acl'
     AND (p.blocks=0 OR cardinality(hidden)=0 OR EXISTS(
       SELECT FROM anchor a WHERE a.snap=p.snap AND a.part=p.part AND NOT a.ref=ANY(hidden)))
 ) t
 WHERE r.rev=ANY(allowed) AND NOT r.revoked AND NOT d.revoked;
 PERFORM demand((SELECT count(*) FROM scan_item WHERE scan=id AND part IS NULL)=cardinality(allowed),'scope mismatch');
 UPDATE scan SET state='active' WHERE scan=id;
END $$;
GRANT EXECUTE ON FUNCTION start_scan(bigint,ident,ident,digest,ident,jsonb,ident[],text[]) TO fs_coordinator;
REVOKE EXECUTE ON FUNCTION start_scan(bigint,ident,ident,digest,ident,jsonb,ident[],text[]) FROM PUBLIC;
COMMIT;
