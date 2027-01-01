SELECT q.rev::text, (SELECT count(*) FROM wrk_rebuild AS b WHERE b.rev = q.rev)
FROM pending_read AS q
WHERE NOT (q.rev::text = ANY($1::text[]))
AND NOT EXISTS (
    SELECT FROM wrk_read_retry AS t
    WHERE t.rev = q.rev AND t.due_at > statement_timestamp()
)
AND EXISTS (
    SELECT FROM lib_revision AS r
    JOIN lib_replica AS u USING (sha)
    WHERE r.rev = q.rev AND u.state = 'held'
)
ORDER BY q.received_at, q.rev
LIMIT 1;
