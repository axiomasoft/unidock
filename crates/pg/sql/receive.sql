SELECT doc::text, rev::text, request_sha::bytea, replica_alive
FROM receive_bound($1,$14,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,'disk',$13,'1','infinity');
