-- Rank before removing denied versions. A denied latest version closes
-- current search for the entire document. Scan addresses remain historical.
SELECT r.doc::text,r.rev::text,h.snap::text,
 row_number() OVER (PARTITION BY r.doc ORDER BY r.version_no DESC)=1 AS latest,
 NOT d.revoked AND NOT r.revoked AND r.acl='acl' AND
  (path_ok(r.rev) OR (r.availability='missing' AND r.parent IS NULL AND x.occurrence='direct'))
  AND (h.snap IS NULL OR (s.state='sealed'
    AND NOT EXISTS(SELECT FROM lib_part p WHERE p.snap=s.snap AND p.acl<>'acl'))) AS approved, readable(s.snap) AS usable,
 m.snap IS NOT NULL AS indexed, m.incomplete,
 jsonb_build_object('v',1,'delivery_key',coalesce(a.delivery_key,'inventory'),
  'external',jsonb_build_object('kind',x.kind,'object_key',x.object_key,
    'version_key',x.version_key,'occurrence',x.occurrence),
  'origin',x.origin,'version_no',r.version_no,'bytes',coalesce(b.bytes,0),
  'sha',coalesce(encode(b.sha,'hex'),repeat('0',64)),'acl',r.acl) AS command,
 ($2::text IS NULL OR EXISTS(
   SELECT FROM (SELECT DISTINCT ON (t.rev,t.author,t.visibility) t.present
    FROM lib_tag t WHERE t.doc=r.doc AND (t.rev IS NULL OR t.rev=r.rev)
     AND t.namespace=$2 AND t.label=$3 AND (t.visibility='shared' OR t.author=$1)
    ORDER BY t.rev,t.author,t.visibility,t.seq DESC) visible WHERE present)) AS tagged
FROM host_refs x JOIN lib_revision r USING(doc,rev) JOIN lib_document d USING(doc)
LEFT JOIN lib_blob b USING(sha) LEFT JOIN lib_head h USING(rev)
LEFT JOIN lib_snapshot s USING(rev,snap)
LEFT JOIN srch_index_member m ON m.snap=h.snap AND m.gen=(SELECT active_index FROM lib_gate)
LEFT JOIN LATERAL (SELECT delivery_key FROM lib_acquisition WHERE source=$1 AND rev=r.rev
 ORDER BY received_at LIMIT 1) a ON true
WHERE x.source=$1
ORDER BY r.doc,r.version_no DESC
