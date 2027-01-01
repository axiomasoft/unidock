WITH pending AS (
    SELECT count(*) AS pending_count, min(received_at) AS oldest_pending_at
    FROM fs.pending_read
), seals AS (
    SELECT max(ts) AS last_sealed_at
    FROM fs.wrk_event
    WHERE kind = 'snapshot.sealed'
), snapshots AS (
    SELECT
        count(*) FILTER (WHERE state = 'sealed') AS goodput_snapshots,
        -- start() generates UUIDv7, but the ident domain also accepts non-UUID keys.
        count(*) FILTER (
            WHERE state = 'building'
                AND CASE WHEN pg_input_is_valid(snap, 'uuid') THEN uuid_extract_timestamp(snap::uuid) END
                    < statement_timestamp() - interval '300 seconds'
        ) AS stale_building_count
    FROM fs.lib_snapshot
)
SELECT jsonb_build_object(
    'schema', 'observability/1',
    'pending_count', pending_count,
    'oldest_pending_age_s', extract(epoch FROM statement_timestamp() - oldest_pending_at)::double precision,
    'last_sealed_at', last_sealed_at,
    'seconds_since_last_seal', extract(epoch FROM statement_timestamp() - last_sealed_at)::double precision,
    'stale_building_count', stale_building_count,
    'lost_replicas', (
        SELECT count(*) FROM fs.lib_replica WHERE state = 'lost'
    ),
    'expired_leases', (
        SELECT count(*)
        FROM fs.wrk_job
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
        SELECT count(*) FROM fs.wrk_job WHERE state = 'done'
    ),
    'goodput_snapshots', goodput_snapshots,
    'attempts_total', (
        SELECT count(*) FROM fs.wrk_attempt
    ),
    'consumer_lag_by_consumer', coalesce((
        SELECT jsonb_agg(jsonb_build_object('consumer', consumer, 'pending', pending) ORDER BY consumer)
        FROM (
            SELECT consumer, count(*) AS pending
            FROM fs.wrk_delivery
            WHERE ack IS NULL
            GROUP BY consumer
        ) lag
    ), '[]'::jsonb),
    'consumer_lag_max', coalesce((
        SELECT max(pending)::bigint
        FROM (
            SELECT count(*) AS pending
            FROM fs.wrk_delivery
            WHERE ack IS NULL
            GROUP BY consumer
        ) lag
    ), 0)
)
FROM pending CROSS JOIN seals CROSS JOIN snapshots;
