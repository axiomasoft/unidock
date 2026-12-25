SELECT f.issue::text,f.snap::text,f.kind,f.state,f.reporter::text,h.snap::text AS head,
       EXISTS(SELECT FROM pol_affected_node a WHERE a.issue=f.issue AND node='*') AS whole
FROM pol_finding f JOIN lib_snapshot s USING(snap) JOIN lib_head h USING(rev)
JOIN host_refs x ON x.rev=s.rev
WHERE f.issue=ANY($1) AND x.source=$2 AND path_ok(s.rev)
  AND EXISTS(SELECT FROM rev_reviewer WHERE source=x.source AND actor=$3);
