-- Check the complete inventory, including references copied from other parts.
SELECT n.inventory='complete' AND n.state='sealed' AND n.rev=o.rev
 AND n.snap<>o.snap AND n.expected=(SELECT count(*) FROM lib_part WHERE snap=n.snap)
 AND NOT EXISTS (
   SELECT FROM lib_part b WHERE b.snap=n.snap AND (b.state='gap' OR
     b.blocks<>(SELECT count(*) FROM lib_block l WHERE l.snap=b.snap AND l.part=b.part)))
 AND NOT EXISTS (
   SELECT FROM lib_block b WHERE b.snap=n.snap AND (b.packed_sha<>sha256(b.body)
      OR (b.codec<>'zstd1' AND (b.raw_size<>octet_length(b.body) OR b.packed_sha<>b.raw_sha))
      OR NOT EXISTS(SELECT FROM lib_anchor a WHERE (a.snap,a.part,a.n)=(b.snap,b.part,b.n))))
 AND NOT EXISTS (
   SELECT FROM wrk_input i JOIN rev_amendment a USING(job)
   WHERE a.issue=ANY($3) AND i.snap=o.snap AND NOT EXISTS (
      SELECT FROM lib_anchor x JOIN lib_anchor y USING(part,ref)
      WHERE x.snap=i.snap AND x.ref=i.ref AND y.snap=n.snap AND x.locator=y.locator))
 AND NOT EXISTS (SELECT FROM invalid_output i WHERE i.snap=n.snap)
 AND EXISTS (SELECT FROM lib_handler h WHERE h.spec=n.reader AND h.status='enabled')
FROM lib_snapshot n,lib_snapshot o WHERE n.snap=$1 AND o.snap=$2;
