-- The installed rows must form an exact prefix before any application DDL runs.
DO $validate$
DECLARE
    bad integer;
BEGIN
    SELECT h.version INTO bad
      FROM install.history AS h
      LEFT JOIN pg_temp.expected_migration AS e USING (version)
     WHERE h.sha IS DISTINCT FROM e.sha
     ORDER BY h.version LIMIT 1;
    IF FOUND THEN
        RAISE EXCEPTION 'unknown or changed migration %', bad;
    END IF;
    IF (SELECT count(*) <> coalesce(max(version), 0) FROM install.history) THEN
        RAISE EXCEPTION 'non-contiguous migration history';
    END IF;
END
$validate$;
