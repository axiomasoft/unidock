SELECT jsonb_build_object('scan',$1::text,
 'closed',(SELECT state='closed' FROM srch_scan WHERE scan=$1),
 'revisions',count(*) FILTER(WHERE part IS NULL),
 'disputed',count(*) FILTER(WHERE state='denied'),
 'missing',count(*) FILTER(WHERE state='missing'),
 'parts',count(part),'checked',count(part) FILTER(WHERE state='read'),
 'pending',count(*) FILTER(WHERE state='pending'),
 'empty',count(*) FILTER(WHERE result->>'state'='empty'),
 'gaps',count(*) FILTER(WHERE result->>'reason' IS NOT NULL AND result->>'state'<>'empty'),
 'unknown_remainder',coalesce(bool_or(state<>'read' OR
    (result->>'reason' IS NOT NULL AND result->>'state'<>'empty')),false),
 'matched_parts',count(*) FILTER(WHERE (result->>'matches')::bigint>0),
 'matches',coalesce(sum((result->>'matches')::bigint),0),
 'bytes',coalesce(sum((result->>'bytes')::bigint),0))
FROM srch_scan_item i LEFT JOIN srch_contribution c ON c.scan=i.scan AND c.pos=i.pos AND c.proof=i.proof
WHERE i.scan=$1
