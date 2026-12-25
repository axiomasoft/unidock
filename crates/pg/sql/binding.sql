SELECT x.source::text,x.doc::text,encode(a.request_sha,'hex'),
    jsonb_build_object('v',1,'delivery_key',a.delivery_key,'external',jsonb_build_object(
    'kind',x.kind,'object_key',x.object_key,'version_key',x.version_key,'occurrence',x.occurrence),
    'origin',x.origin,'version_no',r.version_no,'bytes',b.bytes,'sha',encode(b.sha,'hex'),'acl',r.acl)
    FROM host_refs x JOIN lib_revision r USING(rev,doc) JOIN lib_blob b USING(sha)
    JOIN lib_acquisition a ON a.rev=x.rev AND a.source=x.source
    WHERE x.rev=$1 AND path_ok(x.rev)
      AND ($2::text IS NULL OR (x.source=$2 AND x.doc=$3 AND a.request_sha=$4))
    ORDER BY a.received_at LIMIT 1;
