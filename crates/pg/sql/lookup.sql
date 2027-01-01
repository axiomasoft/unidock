SELECT t.snap::text,t.ref::text,t.fragment,t.mapping,t.body
FROM srch_entry t JOIN lib_anchor a USING(snap,ref)
JOIN srch_index_member m ON m.entry_gen=t.gen AND m.snap=t.snap
WHERE m.gen=$1 AND m.snap=ANY($3::text[]) AND t.snap=ANY($3::text[])
 AND (t.snap,t.ref,t.fragment)>($4::text COLLATE "C",$5::text COLLATE "C",$6)
 AND (/*match*/)
 AND readable(t.snap,t.ref)
 AND (cardinality($8::text[])=0 OR NOT EXISTS(
  SELECT FROM jsonb_array_elements(t.mapping->'ranges') v
  WHERE v->'address'->>'ref'=ANY($8::text[]) OR EXISTS(
   SELECT FROM unnest($8::text[]) denied WHERE starts_with(denied,(v->'address'->>'ref')||'-s'))))
ORDER BY t.snap,t.ref,t.fragment LIMIT $7
