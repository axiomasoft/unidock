-- Seek in publication order and stop before authorizing unrelated revisions.
-- Only identities cross the DB boundary here. lookup.sql fetches the actual
-- payload after a command grant and a new check under the shared gate.
SELECT m.snap::text,t.ref::text,t.fragment
FROM srch_index_member m
JOIN LATERAL (
    SELECT ref,fragment FROM srch_entry
    WHERE gen=m.entry_gen AND snap=m.snap AND (/*match*/ FALSE)
      AND (SELECT x.source FROM lib_snapshot s JOIN host_refs x USING(rev)
           JOIN lib_revision r USING(rev,doc)
           WHERE s.snap=srch_entry.snap AND r.acl='acl' AND NOT r.revoked)=$7
    ORDER BY ref,fragment OFFSET 0
) t ON true
WHERE m.gen=$1 AND m.snap>=$3
  AND (m.snap,t.ref,t.fragment)>($3::text COLLATE "C",$4::text COLLATE "C",$5)
ORDER BY m.snap,t.ref,t.fragment
LIMIT $6
