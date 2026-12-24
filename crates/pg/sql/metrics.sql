SELECT jsonb_build_object(
    'ready', ready,
    'epoch', epoch,
    'queue', (SELECT count(*) FROM pending_read),
    'incomplete', (SELECT count(*) FROM snapshot WHERE state = 'failed'),
    'lost', (SELECT count(*) FROM replica WHERE state = 'lost'),
    'gaps', (SELECT count(*) FROM part WHERE state = 'gap'),
    'replays', (SELECT count(*) FROM audit WHERE action = 'replay'),
    'calls', (SELECT count(*) FROM observation WHERE kind = 'call.armed')
)
FROM gate;
