SELECT EXISTS (
    SELECT FROM run r JOIN amendment a ON a.issue=$1
    JOIN job j ON j.job=a.job JOIN run old ON old.run=j.run
    JOIN handler h ON h.spec=r.profile
    WHERE r.snap=$2 AND r.state='complete' AND r.actor=$3 AND r.run<>old.run
      AND r.scope->'plan'=old.scope->'plan' AND r.profile<>old.profile
      AND EXISTS (
          SELECT FROM job n JOIN candidate c USING(job)
          JOIN input x USING(job,item) JOIN input original
            ON original.job=a.job AND original.item=a.item
          WHERE n.run=r.run AND n.state='done' AND c.item=a.item
            AND x.input_sha=original.input_sha AND readable(n.snap,c.id)
            AND coalesce(c.payload->'spelling',c.payload->'decimal')=a.proposal)
      AND h.status='enabled' AND readable(r.snap,r.run) AND r.plan_sha=$4
);
