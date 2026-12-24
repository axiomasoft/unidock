-- Link the target and required context, including transforms, to their
-- addressed candidate. Keep the aggregate invalid if any participant fails.
WITH edges AS (
 SELECT i.snap, i.ref AS basis, c.id AS result, 'input'::fs.ident reason
 FROM candidate c JOIN evidence e USING(job,id) JOIN input i ON (i.job,i.item)=(e.job,e.item)
 WHERE c.job=$1
 UNION
 SELECT j.snap,c.id,j.job,'candidate' FROM job j JOIN candidate c USING(job) WHERE j.job=$1
 UNION
 SELECT snap,job,run,'aggregate' FROM job WHERE job=$1
 UNION
 SELECT j.snap,d.prior,j.job,'dependency' FROM dependency d JOIN job j USING(job) WHERE j.job=$1
)
INSERT INTO influence SELECT * FROM edges ON CONFLICT DO NOTHING;
