SELECT jsonb_build_object(
    'rev', s.rev, 'snap', s.snap, 'state', s.state,
    'reader', encode(s.reader, 'hex'), 'reason', s.reason,
    'prior_requests', (SELECT count(*) FROM wrk_rebuild AS b WHERE b.rev = s.rev)
)
FROM lib_snapshot AS s
INNER JOIN lib_revision AS r USING (rev)
LEFT JOIN lib_head AS h USING (rev)
WHERE s.state = $2 AND path_ok(s.rev)
    AND EXISTS (SELECT FROM host_refs AS x WHERE x.rev = s.rev AND x.source = $1)
    AND EXISTS (SELECT FROM lib_replica AS u WHERE u.sha = r.sha AND u.state = 'held')
    AND NOT EXISTS (SELECT FROM lib_snapshot AS b WHERE b.rev = s.rev AND b.state = 'building')
    AND ((s.state = 'sealed' AND h.snap = s.snap AND readable(s.snap))
        OR (s.state = 'failed' AND h.snap IS NULL AND s.snap = (
            SELECT f.snap FROM lib_snapshot AS f WHERE f.rev = s.rev
            ORDER BY f.created_at DESC, f.snap DESC LIMIT 1
        )))
    AND CASE $3::text
        WHEN 'rev' THEN s.rev::text
        WHEN 'doc' THEN r.doc::text
        WHEN 'reason' THEN s.reason::text
        WHEN 'reader' THEN encode(s.reader, 'hex')
    END = $4
ORDER BY s.created_at, s.snap
LIMIT $5
