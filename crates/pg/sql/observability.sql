SELECT jsonb_build_object(
    'schema', 'observability/1',
    'expired_leases', (
        SELECT count(*)
        FROM fs.job
        WHERE state = 'leased' AND expires <= clock_timestamp()
    ),
    'n_dead_tup', (
        SELECT coalesce(sum(n_dead_tup), 0)::bigint
        FROM pg_stat_user_tables
        WHERE schemaname = 'fs'
    ),
    'max_backend_xmin_age', (
        SELECT coalesce(max(age(backend_xmin))::bigint, 0)::bigint
        FROM pg_stat_activity
        WHERE backend_xmin IS NOT NULL
    ),
    'goodput_jobs', (
        SELECT count(*) FROM fs.job WHERE state = 'done'
    ),
    'goodput_snapshots', (
        SELECT count(*) FROM fs.snapshot WHERE state = 'sealed'
    ),
    'attempts_total', (
        SELECT count(*) FROM fs.attempt
    ),
    'consumer_lag_by_consumer', coalesce((
        SELECT jsonb_agg(jsonb_build_object('consumer', consumer, 'pending', pending) ORDER BY consumer)
        FROM (
            SELECT consumer, count(*) AS pending
            FROM fs.delivery
            WHERE ack IS NULL
            GROUP BY consumer
        ) lag
    ), '[]'::jsonb),
    'consumer_lag_max', coalesce((
        SELECT max(pending)::bigint
        FROM (
            SELECT count(*) AS pending
            FROM fs.delivery
            WHERE ack IS NULL
            GROUP BY consumer
        ) lag
    ), 0)
);
