SELECT EXISTS(
    SELECT FROM eligible_amendment t CROSS JOIN lib_gate g
    WHERE t.issue=$1 AND t.source=$2 AND purpose=$3 AND processor=$4
      AND g.ready AND epoch=$5 AND watermark=$6
);
