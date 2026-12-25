SELECT f.command::text,a.proposal #>> '{}' AS digest,j.run::text,a.observation->'result'->>'id' AS output
FROM pol_quality_change q JOIN pol_finding f USING(issue) JOIN rev_amendment a USING(issue)
JOIN wrk_job j ON j.job=a.job JOIN wrk_run u ON u.run=j.run
JOIN lib_handler h ON h.spec=u.profile
WHERE q.eid=$1 AND f.kind='consumer' AND f.state='fixed' AND q.state='fixed'
 AND h.status='enabled' AND readable(u.snap,u.run)
 AND NOT EXISTS(SELECT FROM rev_review_action d WHERE d.issue=f.issue AND d.action='withdrawn')
 AND NOT EXISTS(SELECT FROM wrk_input i WHERE i.job=a.job
                AND (i.snap<>f.snap OR NOT readable(i.snap,i.ref)));
