-- Design probe for D18 on a disposable PG19 cluster after 08. One space per DB.
BEGIN;
SET LOCAL search_path=fs,pg_catalog;
CREATE TABLE external_document(
  source ident, kind ident, object_key ident, occurrence ident,
  doc ident UNIQUE NOT NULL REFERENCES document,
  PRIMARY KEY(source,kind,object_key,occurrence)
);
CREATE TABLE external_version(
  doc ident REFERENCES external_document(doc), version_key ident,
  origin jsonb NOT NULL CHECK(jsonb_typeof(origin)='array'), rev ident UNIQUE NOT NULL, PRIMARY KEY(doc,version_key),
  FOREIGN KEY(rev,doc) REFERENCES revision(rev,doc)
);
CREATE TRIGGER immutable BEFORE UPDATE OR DELETE ON external_document FOR EACH ROW EXECUTE FUNCTION protect();
CREATE TRIGGER immutable BEFORE UPDATE OR DELETE ON external_version FOR EACH ROW EXECUTE FUNCTION protect();

CREATE VIEW host_refs AS
 SELECT m.source,m.kind,m.object_key,m.occurrence,v.version_key,v.origin,m.doc,v.rev
 FROM external_document m JOIN external_version v USING(doc);

-- Входы только от локального адаптера после авторизации peer, строгого декодирования и G0.
CREATE ROLE fs_ingress NOLOGIN;
CREATE ROLE fs_standalone NOLOGIN;
GRANT USAGE ON SCHEMA fs TO fs_ingress,fs_standalone;
REVOKE EXECUTE ON FUNCTION receive FROM fs_coordinator;
REVOKE INSERT ON revision,acquisition,document,replica,blob FROM fs_coordinator;
GRANT SELECT ON host_refs,external_document,external_version TO fs_coordinator;
-- Отдельный автономный контур, для него не выдавать членство в fs_ingress и наоборот.
GRANT fs_coordinator TO fs_standalone;
GRANT INSERT ON revision,acquisition,document,replica,blob TO fs_standalone;
GRANT EXECUTE ON FUNCTION receive TO fs_standalone;

CREATE FUNCTION host_status(e bigint,src ident,k ident,fp digest)
RETURNS TABLE(doc ident,rev ident,request_sha digest,replica_alive boolean)
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,fs,pg_temp AS $$
DECLARE a acquisition;
BEGIN
 PERFORM guard(e);
 SELECT * INTO a FROM acquisition WHERE source=src AND delivery_key=k;
 IF NOT FOUND THEN RETURN; END IF;
 PERFORM demand(path_ok(a.rev),'denied');
 PERFORM demand(a.request_sha=fp,'request conflict');
 RETURN QUERY SELECT h.doc,h.rev,a.request_sha,EXISTS(SELECT FROM replica u WHERE u.sha=r.sha AND u.state='held')
 FROM host_refs h JOIN revision r ON r.rev=h.rev
 WHERE h.rev=a.rev AND h.source=src AND a.source_proof->'ref'=jsonb_build_array(h.kind,h.object_key,h.occurrence,h.version_key);
 PERFORM demand(FOUND,'binding missing');
END $$;

CREATE FUNCTION receive_bound(e bigint,src ident,k ident,fp digest,ty ident,key_id ident,occ ident,
 vk ident,v bigint,chain jsonb,rule ident,h digest,sz bigint,st ident,obj ident,ov ident,until_ts timestamptz)
RETURNS TABLE(doc ident,rev ident,request_sha digest,replica_alive boolean)
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,fs,pg_temp AS $$
DECLARE d ident; r ident; prior external_version; ref jsonb; rec acquisition;
BEGIN
 PERFORM FROM gate WHERE ready AND epoch=e FOR UPDATE;
 PERFORM demand(FOUND,'stale policy');
 -- Новый оператор после ожидания под READ COMMITTED.
 SELECT m.doc INTO d FROM external_document m WHERE
   (m.source,m.kind,m.object_key,m.occurrence)=(src,ty,key_id,occ);
 SELECT * INTO rec FROM acquisition a WHERE a.source=src AND a.delivery_key=k;
 IF FOUND THEN PERFORM demand(path_ok(rec.rev),'denied'); END IF;
 PERFORM demand(jsonb_typeof(chain)='array' AND jsonb_array_length(chain)<=32 AND
   ((occ='direct')=(chain='[]'::jsonb)) AND
   NOT EXISTS(SELECT FROM jsonb_array_elements(chain) x WHERE NOT (x ?& ARRAY['kind','id','version','ordinal','inventory'])
    OR (x->>'kind',x->>'id',x->>'version')=(ty,key_id,vk)) AND
   NOT EXISTS(SELECT FROM jsonb_array_elements(chain) x GROUP BY x->>'kind',x->>'id',x->>'version' HAVING count(*)>1),'origin');
 d:=coalesce(d,uuidv7()::text);
 SELECT * INTO prior FROM external_version m WHERE m.doc=d AND m.version_key=vk;
 IF FOUND THEN
   PERFORM demand(path_ok(prior.rev),'denied');
   PERFORM demand(prior.origin=chain AND EXISTS(SELECT FROM revision b JOIN blob z USING(sha)
    WHERE b.rev=prior.rev AND (b.version_no,b.acl,b.sha,z.bytes)=(v,rule,h,sz)),'version conflict');
 ELSE
   PERFORM demand(rec.rev IS NULL AND NOT EXISTS(SELECT FROM revision b WHERE b.doc=d AND b.version_no=v),'version conflict');
 END IF;
 ref:=jsonb_build_array(ty,key_id,occ,vk);
 r:=receive(e,src,k,fp,uuidv7()::text,d,v,NULL,NULL,rule,h,sz,st,obj,ov,until_ts,jsonb_build_object('ref',ref));
 IF prior.rev IS NULL THEN
   INSERT INTO external_document VALUES(src,ty,key_id,occ,d) ON CONFLICT DO NOTHING;
   INSERT INTO external_version VALUES(d,vk,chain,r);
 ELSE PERFORM demand(prior.rev=r,'binding conflict'); END IF;
 RETURN QUERY SELECT * FROM host_status(e,src,k,fp);
END $$;
REVOKE EXECUTE ON FUNCTION receive_bound,host_status FROM PUBLIC;
GRANT EXECUTE ON FUNCTION receive_bound,host_status TO fs_ingress;
COMMIT;
