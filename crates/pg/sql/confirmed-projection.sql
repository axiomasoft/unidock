SELECT f.command::text,a.proposal #>> '{}' AS digest,j.run::text,a.observation->'result'->>'id' AS output
FROM quality_change q JOIN finding f USING(issue) JOIN amendment a USING(issue)
JOIN job j ON j.job=a.job JOIN run u ON u.run=j.run
JOIN handler h ON h.spec=u.profile
WHERE q.eid=$1 AND f.kind='consumer' AND f.state='fixed' AND q.state='fixed'
 AND h.status='enabled' AND readable(u.snap,u.run)
 AND NOT EXISTS(SELECT FROM review_action d WHERE d.issue=f.issue AND d.action='withdrawn')
 AND NOT EXISTS(SELECT FROM input i WHERE i.job=a.job
                AND (i.snap<>f.snap OR NOT readable(i.snap,i.ref)));
