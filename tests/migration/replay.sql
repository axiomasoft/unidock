-- Rebuild the final multiset from an initially empty projection plus its
-- ordered change log. Consume exactly one prior row for each update/delete.
CREATE TEMP TABLE replayed(entity text, body jsonb);
DO $$
DECLARE
  delta_row shadow.delta;
  t record;
  differs boolean;
BEGIN
  FOR delta_row IN SELECT * FROM shadow.delta ORDER BY pos LOOP
    IF delta_row.op IN ('UPDATE','DELETE') THEN
      DELETE FROM replayed WHERE ctid = (
        SELECT ctid FROM replayed
        WHERE entity=delta_row.entity AND body=delta_row.prior LIMIT 1
      );
      IF NOT FOUND THEN RAISE EXCEPTION 'missing prior row at %', delta_row.pos; END IF;
    END IF;
    IF delta_row.op IN ('UPDATE','INSERT') THEN
      INSERT INTO replayed VALUES(delta_row.entity,delta_row.current_row);
    END IF;
  END LOOP;
  FOR t IN SELECT schemaname,tablename FROM pg_tables WHERE schemaname IN ('fs','sink') LOOP
    EXECUTE format('WITH a AS (SELECT body FROM replayed WHERE entity=$1),
        b AS (SELECT to_jsonb(x) FROM %I.%I x)
        SELECT EXISTS((TABLE a EXCEPT ALL TABLE b) UNION ALL (TABLE b EXCEPT ALL TABLE a))',
        t.schemaname,t.tablename)
      INTO differs USING t.schemaname||'.'||t.tablename;
    IF differs THEN RAISE EXCEPTION 'incomplete replay of %', t.tablename; END IF;
  END LOOP;
END $$;
