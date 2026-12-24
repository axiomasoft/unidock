-- Laboratory delta against a disposable P03.1 schema. One space per DB.
BEGIN;
SET LOCAL search_path=fs,pg_catalog;
CREATE TABLE external_document(
  source ident, kind ident, object_key ident, occurrence ident,
  doc ident UNIQUE NOT NULL REFERENCES document,
  PRIMARY KEY(source,kind,object_key,occurrence)
);
CREATE TABLE external_version(
  doc ident REFERENCES external_document(doc), version_key ident,
  rev ident UNIQUE NOT NULL, PRIMARY KEY(doc,version_key),
  FOREIGN KEY(rev,doc) REFERENCES revision(rev,doc)
);
CREATE TRIGGER immutable BEFORE UPDATE OR DELETE ON external_document FOR EACH ROW EXECUTE FUNCTION protect();
CREATE TRIGGER immutable BEFORE UPDATE OR DELETE ON external_version FOR EACH ROW EXECUTE FUNCTION protect();

-- Trusted coordinator only. Run after receive() in the SAME transaction. No external I/O.
CREATE FUNCTION bind_received(e bigint, origin ident,k ident,r ident,ty ident,obj ident,occ ident,v ident)
RETURNS ident LANGUAGE plpgsql SET search_path=fs,pg_catalog AS $$
DECLARE d ident;
BEGIN
 PERFORM FROM gate WHERE ready AND epoch=e FOR UPDATE;
 PERFORM demand(FOUND,'stale policy');
 SELECT t.doc INTO d FROM acquisition a JOIN revision t USING(rev)
 WHERE a.source=origin AND a.delivery_key=k AND a.rev=r
   AND t.parent IS NULL AND path_ok(t.rev)
   AND a.source_proof->'ref'=jsonb_build_array(ty,obj,occ,v);
 PERFORM demand(FOUND,'no matching proof');
 INSERT INTO external_document VALUES(origin,ty,obj,occ,d) ON CONFLICT DO NOTHING;
 PERFORM demand(EXISTS(SELECT FROM external_document x WHERE
   (x.source,x.kind,x.object_key,x.occurrence,x.doc)=(origin,ty,obj,occ,d)),'external document conflict');
 INSERT INTO external_version VALUES(d,v,r) ON CONFLICT DO NOTHING;
 PERFORM demand(EXISTS(SELECT FROM external_version x WHERE
   (x.doc,x.version_key,x.rev)=(d,v,r)),'external version conflict');
 RETURN r;
END $$;
CREATE VIEW host_refs AS
 SELECT m.source,m.kind,m.object_key,m.occurrence,v.version_key,m.doc,v.rev
 FROM external_document m JOIN external_version v USING(doc);
GRANT SELECT,INSERT ON external_document,external_version TO fs_coordinator;
GRANT SELECT ON host_refs TO fs_coordinator;
REVOKE EXECUTE ON FUNCTION bind_received FROM PUBLIC;
GRANT EXECUTE ON FUNCTION bind_received TO fs_coordinator;
COMMIT;
