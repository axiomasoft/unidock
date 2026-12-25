-- Domain hst_: external host references and D18 binding functions.
BEGIN;
SET LOCAL search_path=fs,pg_catalog,pg_temp;
CREATE TABLE hst_external_document (
 source ident, kind ident, object_key ident, occurrence ident,
 doc ident UNIQUE NOT NULL REFERENCES lib_document,
 PRIMARY KEY(source,kind,object_key,occurrence)
);
CREATE TABLE hst_external_version (
 doc ident REFERENCES hst_external_document(doc), version_key ident,
 origin jsonb NOT NULL CHECK(jsonb_typeof(origin)='array'), rev ident UNIQUE NOT NULL, PRIMARY KEY(doc,version_key),
 FOREIGN KEY(rev,doc) REFERENCES lib_revision(rev,doc)
);
CREATE TRIGGER immutable BEFORE UPDATE OR DELETE ON hst_external_document FOR EACH ROW EXECUTE FUNCTION protect();
CREATE TRIGGER immutable BEFORE UPDATE OR DELETE ON hst_external_version FOR EACH ROW EXECUTE FUNCTION protect();

CREATE VIEW host_refs AS
 SELECT m.source,m.kind,m.object_key,m.occurrence,v.version_key,v.origin,m.doc,v.rev
 FROM hst_external_document m JOIN hst_external_version v USING(doc);

CREATE FUNCTION host_status(e bigint,src ident,k ident,fp digest)
RETURNS TABLE(doc ident,rev ident,request_sha digest,replica_alive boolean)
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,fs,pg_temp AS $$
DECLARE a lib_acquisition;
BEGIN
 PERFORM guard(e);
 SELECT * INTO a FROM lib_acquisition WHERE source=src AND delivery_key=k;
 IF NOT FOUND THEN RETURN; END IF;
 PERFORM demand(path_ok(a.rev),'denied');
 PERFORM demand(a.request_sha=fp,'request conflict');
 RETURN QUERY SELECT h.doc,h.rev,a.request_sha,EXISTS(SELECT FROM lib_replica u WHERE u.sha=r.sha AND u.state='held')
 FROM host_refs h JOIN lib_revision r ON r.rev=h.rev
 WHERE h.rev=a.rev AND h.source=src AND a.source_proof->'ref'=jsonb_build_array(h.kind,h.object_key,h.occurrence,h.version_key);
 PERFORM demand(FOUND,'binding missing');
END $$;

CREATE FUNCTION receive_bound(e bigint,src ident,k ident,fp digest,ty ident,key_id ident,occ ident,
 vk ident,v bigint,chain jsonb,rule ident,h digest,sz bigint,st ident,obj ident,ov ident,until_ts timestamptz)
RETURNS TABLE(doc ident,rev ident,request_sha digest,replica_alive boolean)
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,fs,pg_temp AS $$
DECLARE d ident; r ident; prior hst_external_version; ref jsonb; rec lib_acquisition;
BEGIN
 PERFORM FROM lib_gate WHERE ready AND epoch=e FOR UPDATE;
 PERFORM demand(FOUND,'stale policy');
 -- Новый оператор после ожидания под READ COMMITTED.
 SELECT m.doc INTO d FROM hst_external_document m WHERE
   (m.source,m.kind,m.object_key,m.occurrence)=(src,ty,key_id,occ);
 SELECT * INTO rec FROM lib_acquisition a WHERE a.source=src AND a.delivery_key=k;
 IF FOUND THEN PERFORM demand(path_ok(rec.rev),'denied'); END IF;
 PERFORM demand(jsonb_typeof(chain)='array' AND jsonb_array_length(chain)<=32 AND
   ((occ='direct')=(chain='[]'::jsonb)) AND
   NOT EXISTS(SELECT FROM jsonb_array_elements(chain) x WHERE NOT (x ?& ARRAY['kind','id','version','ordinal','inventory'])
    OR (x->>'kind',x->>'id',x->>'version')=(ty,key_id,vk)) AND
   NOT EXISTS(SELECT FROM jsonb_array_elements(chain) x GROUP BY x->>'kind',x->>'id',x->>'version' HAVING count(*)>1),'origin');
 d:=coalesce(d,uuidv7()::text);
 SELECT * INTO prior FROM hst_external_version m WHERE m.doc=d AND m.version_key=vk;
 IF FOUND THEN
   PERFORM demand(path_ok(prior.rev),'denied');
   PERFORM demand(prior.origin=chain AND EXISTS(SELECT FROM lib_revision b JOIN lib_blob z USING(sha)
    WHERE b.rev=prior.rev AND (b.version_no,b.acl,b.sha,z.bytes)=(v,rule,h,sz)),'version conflict');
 ELSE
   PERFORM demand(rec.rev IS NULL AND NOT EXISTS(SELECT FROM lib_revision b WHERE b.doc=d AND b.version_no=v),'version conflict');
 END IF;
 ref:=jsonb_build_array(ty,key_id,occ,vk);
 r:=receive(e,src,k,fp,uuidv7()::text,d,v,NULL,NULL,rule,h,sz,st,obj,ov,until_ts,jsonb_build_object('ref',ref));
 IF prior.rev IS NULL THEN
   INSERT INTO hst_external_document VALUES(src,ty,key_id,occ,d) ON CONFLICT DO NOTHING;
   INSERT INTO hst_external_version VALUES(d,vk,chain,r);
 ELSE PERFORM demand(prior.rev=r,'binding conflict'); END IF;
 RETURN QUERY SELECT * FROM host_status(e,src,k,fp);
END $$;
COMMIT;
