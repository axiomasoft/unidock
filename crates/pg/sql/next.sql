SELECT rev::text FROM acquisition a WHERE path_ok(rev)
 AND EXISTS(SELECT FROM revision r JOIN replica u USING(sha) WHERE r.rev=a.rev AND u.state='held')
 AND NOT EXISTS
    (SELECT FROM snapshot s WHERE s.rev=a.rev AND s.state<>'building') ORDER BY received_at LIMIT 1;
