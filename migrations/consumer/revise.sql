-- Within the inbox transaction only. Link the host's precomputed result to
-- the exact proof and original run accepted by that consumer.
INSERT INTO sink.revised(space,consumer,command,version,result,resolved_by,incarnation_id)
SELECT f.space,f.consumer,f.command,encode(f.proof,'hex'),f.corrected,$3,e.incarnation_id
FROM sink.pending_feedback f JOIN sink.effect e USING(space,incarnation_id,consumer,eid)
WHERE f.space=$1::text::uuid AND f.consumer=$2 AND f.command=$4
  AND encode(f.proof,'hex')=$5 AND e.logical_key='run-'||$6
  AND f.evidence->>'run'=$6 AND f.output_id=$7
ON CONFLICT DO NOTHING;
