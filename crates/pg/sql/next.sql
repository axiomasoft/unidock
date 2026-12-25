SELECT q.rev::text
FROM pending_read AS q
WHERE EXISTS (
    SELECT FROM lib_revision AS r
    JOIN lib_replica AS u USING (sha)
    WHERE r.rev = q.rev AND u.state = 'held'
)
ORDER BY q.received_at, q.rev
LIMIT 1;
