SELECT g.space::text, g.incarnation_id::text, e.kind, e.epoch, e.proof::bytea, e.rev::text, e.snap::text,
       d.ack::bytea, r.doc::text, e.head_generation,
       h.snap=e.snap AND path_ok(e.rev) AND readable(e.snap)
       AND (e.kind <> 'head.promoted' OR e.head_generation=(
           SELECT max(prev.head_generation) FROM wrk_event prev WHERE prev.rev=e.rev))
       AND (e.run IS NULL OR readable(e.snap,e.run) AND EXISTS (
           SELECT FROM wrk_run u JOIN lib_handler spec ON spec.spec=u.profile
           WHERE u.run=e.run AND u.state IN ('complete','partial') AND spec.status='enabled')
           AND NOT EXISTS (
           SELECT FROM wrk_job j JOIN wrk_input i USING(job)
           LEFT JOIN wrk_candidate c USING(job,item)
           WHERE j.run=e.run AND (i.snap<>e.snap OR NOT readable(i.snap,i.ref) OR NOT readable(j.snap,j.job)
              OR NOT readable(j.snap,c.id) OR NOT path_ok((SELECT rev FROM lib_snapshot WHERE snap=i.snap)))))
       AND NOT EXISTS(SELECT FROM lib_revision later WHERE later.doc=r.doc AND later.version_no>r.version_no)
       AS can_apply,
       g.epoch AS policy_epoch, e.run::text, x.source::text, g.watermark::text
FROM wrk_event e JOIN wrk_delivery d USING(eid) JOIN wrk_subscriber sub USING(consumer)
JOIN lib_revision r USING(rev) JOIN host_refs x ON x.rev=r.rev
LEFT JOIN lib_head h ON h.rev=r.rev CROSS JOIN lib_gate g
WHERE sub.active AND sub.wire_version=1 AND NOT sub.shadow AND e.kind=ANY(sub.event_kinds)
  AND d.consumer=$1 AND e.eid=$2;
