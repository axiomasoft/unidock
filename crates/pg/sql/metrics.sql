SELECT jsonb_build_object(
    'ready', ready,
    'epoch', epoch,
    'queue', (SELECT count(*) FROM pending_read),
    'incomplete', (SELECT count(*) FROM lib_snapshot WHERE state = 'failed'),
    'lost', (SELECT count(*) FROM lib_replica WHERE state = 'lost'),
    'gaps', (SELECT count(*) FROM lib_part WHERE state = 'gap'),
    'replays', (SELECT count(*) FROM lib_audit WHERE action = 'replay'),
    'calls', (SELECT count(*) FROM wrk_observation WHERE kind = 'call.armed')
)
FROM lib_gate;
