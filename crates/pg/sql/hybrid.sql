-- Authorize ranges before ranking in every channel. With no anchor denials,
-- scope_snaps already excludes unreadable snapshots and visible stays empty.
-- Probe one extra row per channel to report overflow without scoring that row.
WITH scope_snaps AS MATERIALIZED (
    SELECT m.entry_gen AS gen, m.snap
    FROM srch_index_member m
    WHERE m.gen = $1 AND m.snap = ANY($3::text[])
),
visible AS MATERIALIZED (
    SELECT t.gen, t.snap, t.ref, t.fragment
    FROM srch_entry t
    JOIN scope_snaps s ON s.gen = t.gen AND s.snap = t.snap
    WHERE cardinality($8::text[]) > 0
      AND readable(t.snap, t.ref)
      AND jsonb_array_length(t.mapping->'ranges') > 0
      AND NOT EXISTS(
          SELECT FROM jsonb_array_elements(t.mapping->'ranges') v
          WHERE v->'address'->>'ref' IS NULL OR v->'address'->>'ref' = ANY($8::text[]) OR EXISTS(
              SELECT FROM unnest($8::text[]) denied
              WHERE starts_with(denied, (v->'address'->>'ref') || '-s')
          )
      )
),
fts AS (
    SELECT snap, ref, fragment,
           row_number() OVER (ORDER BY score DESC, snap, ref, fragment) AS rk
    FROM (
        SELECT e.snap, e.ref, e.fragment,
               ts_rank_cd(e.ts_ru_tech, websearch_to_tsquery('fs.ru_tech'::regconfig, $9)) AS score
        FROM fs.srch_entry_tech_ext e
        JOIN scope_snaps s ON s.gen = e.gen AND s.snap = e.snap
        WHERE $9 <> '' AND e.ts_ru_tech @@ websearch_to_tsquery('fs.ru_tech'::regconfig, $9)
          AND (cardinality($8::text[]) = 0 OR (e.gen, e.snap, e.ref, e.fragment)
               IN (SELECT gen, snap, ref, fragment FROM visible))
        ORDER BY score DESC, e.snap, e.ref, e.fragment
        LIMIT ($16::bigint + 1)
    ) f
),
trgm AS (
    SELECT snap, ref, fragment,
           row_number() OVER (ORDER BY sim DESC, snap, ref, fragment) AS rk
    FROM (
        SELECT e.snap, e.ref, e.fragment,
               fs.word_similarity($15, e.trgm_norm) AS sim
        FROM fs.srch_entry_tech_ext e
        JOIN scope_snaps s ON s.gen = e.gen AND s.snap = e.snap
        WHERE $15 <> ''
          AND $15 OPERATOR(fs.<%) e.trgm_norm
          AND (cardinality($8::text[]) = 0 OR (e.gen, e.snap, e.ref, e.fragment)
               IN (SELECT gen, snap, ref, fragment FROM visible))
        ORDER BY sim DESC, e.snap, e.ref, e.fragment
        LIMIT ($16::bigint + 1)
    ) g
),
codes AS (
    SELECT snap, ref, fragment,
           row_number() OVER (ORDER BY snap, ref, fragment) AS rk
    FROM (
        SELECT e.snap, e.ref, e.fragment
        FROM fs.srch_entry_tech_ext e
        JOIN scope_snaps s ON s.gen = e.gen AND s.snap = e.snap
        WHERE cardinality($10::text[]) > 0
          AND e.code_tokens && $10::text[]
          AND (cardinality($8::text[]) = 0 OR (e.gen, e.snap, e.ref, e.fragment)
               IN (SELECT gen, snap, ref, fragment FROM visible))
        ORDER BY e.snap, e.ref, e.fragment
        LIMIT ($16::bigint + 1)
    ) c
),
nums AS (
    SELECT snap, ref, fragment, row_number() OVER (ORDER BY snap, ref, fragment) AS rk
    FROM (
        SELECT n.snap, n.ref, n.fragment
        FROM srch_observation_number n
        JOIN scope_snaps s ON s.gen = n.gen AND s.snap = n.snap
        WHERE $11::text IS NOT NULL AND n.value = $11::numeric
          AND (cardinality($8::text[]) = 0 OR (n.gen, n.snap, n.ref, n.fragment)
               IN (SELECT gen, snap, ref, fragment FROM visible))
        UNION
        SELECT si.snap, si.ref, si.fragment
        FROM fs.srch_number_si_ext si
        JOIN scope_snaps s ON s.gen = si.gen AND s.snap = si.snap
        WHERE $12::text IS NOT NULL
          AND $13::text IS NOT NULL
          AND $14::text IS NOT NULL
          AND si.si_dimension = $12
          AND si.si_range_low <= $14::numeric
          AND si.si_range_high >= $13::numeric
          AND (cardinality($8::text[]) = 0 OR (si.gen, si.snap, si.ref, si.fragment)
               IN (SELECT gen, snap, ref, fragment FROM visible))
        ORDER BY 1,2,3
        LIMIT ($16::bigint + 1)
    ) u
),
fused AS (
    SELECT snap, ref, fragment,
           sum(score)::float8 AS rank
    FROM (
        SELECT snap, ref, fragment, 1.0 / (60.0 + rk) AS score FROM fts WHERE rk <= $16
        UNION ALL
        SELECT snap, ref, fragment, 1.0 / (60.0 + rk) AS score FROM trgm WHERE rk <= $16
        UNION ALL
        SELECT snap, ref, fragment, 2.0 / (60.0 + rk) AS score FROM codes WHERE rk <= $16
        UNION ALL
        SELECT snap, ref, fragment, 1.0 AS score FROM nums WHERE rk <= $16
    ) parts
    GROUP BY snap, ref, fragment
)
SELECT t.snap::text, t.ref::text, t.fragment, t.mapping, t.body, f.rank,
       (EXISTS (SELECT FROM fts WHERE rk > $16)
        OR EXISTS (SELECT FROM trgm WHERE rk > $16)
        OR EXISTS (SELECT FROM codes WHERE rk > $16)
        OR EXISTS (SELECT FROM nums WHERE rk > $16)) AS truncated
FROM fused f
JOIN scope_snaps s ON s.snap = f.snap
JOIN srch_entry t
  ON t.gen = s.gen AND t.snap = f.snap AND t.ref = f.ref AND t.fragment = f.fragment
JOIN lib_anchor a ON a.snap = t.snap AND a.ref = t.ref
WHERE ($6::int<0 OR (-f.rank, t.snap, t.ref, t.fragment) > (
    SELECT -rank,snap,ref,fragment FROM fused
    WHERE (snap,ref,fragment)=($4::text,$5::text,$6)))
  AND readable(t.snap, t.ref)
  AND (cardinality($8::text[]) = 0 OR (t.gen, t.snap, t.ref, t.fragment)
       IN (SELECT gen, snap, ref, fragment FROM visible))
ORDER BY f.rank DESC, t.snap, t.ref, t.fragment
LIMIT $7
