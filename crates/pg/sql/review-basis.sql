SELECT i.ref::text,i.selector,i.snap::text,s.rev::text,a.part::text,
       b.packed_sha=sha256(b.body)
       AND (b.codec='zstd1' OR (b.raw_size=octet_length(b.body) AND b.raw_sha=b.packed_sha)) AND p.acl='acl' AND path_ok(s.rev)
       AND EXISTS(SELECT FROM lib_replica r WHERE r.sha=v.sha AND r.state='held')
       AND EXISTS(SELECT FROM host_refs x WHERE x.rev=s.rev AND x.source=$2)
       AND NOT EXISTS(SELECT FROM invalid_output d WHERE d.snap=i.snap
           AND d.node IN ('*',i.ref) AND d.issue<>m.issue
           AND d.issue<>ALL($3::text[])) AS intact,
       i.item::text, i.input_sha::bytea
FROM rev_amendment m JOIN wrk_input i USING(job) JOIN lib_snapshot s USING(snap)
JOIN lib_revision v USING(rev) JOIN lib_anchor a USING(snap,ref)
JOIN lib_block b USING(snap,part,n) JOIN lib_part p USING(snap,part)
WHERE m.issue=$1 ORDER BY i.item;
