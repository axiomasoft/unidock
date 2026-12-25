WITH closed AS (
       UPDATE lib_snapshot SET state='failed',reason=$2 WHERE rev=$1 AND state='building' RETURNING snap)
       UPDATE wrk_job SET state='failed',reason=$2,worker=NULL,expires=NULL
       WHERE snap IN (SELECT snap FROM closed) AND stage='read' AND state IN ('ready','leased');
