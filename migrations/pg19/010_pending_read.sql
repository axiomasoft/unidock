-- A receipt is durable. Compute the pending set before the recursive access
-- check, so a completed revision does not cost another walk of its ancestors.
-- No stored queue, second writer or cached permissions.
CREATE VIEW fs.pending_read WITH (security_invoker = true) AS
WITH unfinished AS MATERIALIZED (
    SELECT a.rev, min(a.received_at) AS received_at
    FROM fs.lib_acquisition AS a
    WHERE NOT EXISTS (
        SELECT FROM fs.lib_snapshot AS s
        WHERE s.rev = a.rev AND s.state <> 'building'
    )
    GROUP BY a.rev
)
SELECT rev, received_at
FROM unfinished
WHERE fs.path_ok(rev);

GRANT SELECT ON fs.pending_read TO fs_coordinator;
