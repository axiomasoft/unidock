SELECT h.doc::text,h.rev::text,h.origin,r.sha::bytea,b.bytes,r.acl::text,r.version_no
FROM host_refs h JOIN lib_revision r USING(rev,doc) JOIN lib_blob b USING(sha)
JOIN lib_gate g ON g.ready AND g.epoch=$1 AND g.watermark=$2
WHERE h.source=$7 AND h.kind=$3 AND h.object_key=$4 AND h.occurrence=$5
  AND h.version_key=$6 AND path_ok(h.rev);
