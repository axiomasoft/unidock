-- Installation-wide operator statistics. Include incomplete and historical
-- snapshots. Never return paths, text, selectors, hashes or per-document IDs.
WITH layers AS (
    SELECT CASE
               WHEN p.locator->>'format' IN
                    ('xls','xlsb','xlsx','xlsm','ods','doc','docx','rtf','txt','xml','gge','gsfx','pdf','jpg','png')
                   THEN p.locator->>'format'
               WHEN p.locator ? 'page' THEN 'page'
               WHEN p.locator ? 'entry' THEN 'attachment'
               ELSE 'unknown'
           END AS format,
           CASE
               WHEN b.bounds->>'layer' IN
                    ('paddle','tesseract','darkline','poppler','transform','page',
                     'raster','operators','annotations','visible','hidden')
                   THEN b.bounds->>'layer'
               WHEN b.bounds ? 'layer' THEN 'other'
               WHEN p.locator->>'format' IN ('xls','xlsb','xlsx','xlsm','ods') THEN 'grid'
               ELSE 'record'
           END AS layer,
           b.codec, count(*) AS blocks, sum(b.raw_size) AS raw_bytes,
           sum(octet_length(b.body)) AS stored_bytes
    FROM fs.lib_block AS b
    JOIN fs.lib_part AS p USING (snap, part)
    GROUP BY 1, 2, 3
),
relations AS (
    SELECT name, pg_table_size(rel) AS table_bytes, pg_indexes_size(rel) AS index_bytes
    FROM (VALUES ('block', 'fs.lib_block'::regclass),
                 ('anchor', 'fs.lib_anchor'::regclass),
                 ('search_entry', 'fs.srch_entry'::regclass)) AS objects(name, rel)
),
pools AS (
    SELECT pool, capacity, allocated, capacity - allocated AS available
    FROM fs.lib_resource_pool
)
SELECT jsonb_build_object(
    'schema', 'storage/1',
    'layers', coalesce((SELECT jsonb_agg(l ORDER BY format, layer, codec) FROM layers AS l), '[]'),
    'relations', (SELECT jsonb_agg(r ORDER BY name) FROM relations AS r),
    'pools', coalesce((SELECT jsonb_agg(p ORDER BY pool) FROM pools AS p), '[]'),
    'originals', (SELECT jsonb_build_object('held', count(*), 'held_bytes', coalesce(sum(bytes), 0))
                  FROM fs.lib_replica JOIN fs.lib_blob USING (sha) WHERE state = 'held')
);
