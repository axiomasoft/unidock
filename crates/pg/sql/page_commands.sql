-- Used only with a complete publication and no invalid output. Any newer
-- revision (even one under denial) closes the older version for lookup.
SELECT s.snap::text,r.rev::text,
 jsonb_build_object('v',1,'delivery_key',coalesce(a.delivery_key,'inventory'),
  'external',jsonb_build_object('kind',x.kind,'object_key',x.object_key,
   'version_key',x.version_key,'occurrence',x.occurrence),
  'origin',x.origin,'version_no',r.version_no,'bytes',b.bytes,
  'sha',encode(b.sha,'hex'),'acl',r.acl) AS command
FROM lib_snapshot s JOIN lib_revision r USING(rev)
JOIN lib_head h USING(rev,snap) JOIN host_refs x USING(rev,doc)
JOIN lib_blob b ON b.sha=r.sha
LEFT JOIN LATERAL (SELECT delivery_key FROM lib_acquisition
  WHERE source=$1 AND rev=r.rev ORDER BY received_at LIMIT 1) a ON true
WHERE s.snap=ANY($2::text[]) AND x.source=$1 AND r.acl='acl'
 AND s.state='sealed' AND path_ok(r.rev) AND readable(s.snap)
 AND NOT EXISTS (SELECT FROM lib_part p WHERE p.snap=s.snap AND p.acl<>'acl')
 AND NOT EXISTS (SELECT FROM lib_revision newer WHERE newer.doc=r.doc AND newer.version_no>r.version_no)
