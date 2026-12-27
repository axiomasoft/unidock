-- Disposable lab only. Number all changes in commit order under a single locked counter.
CREATE SCHEMA shadow;
CREATE TABLE shadow.cut (id boolean PRIMARY KEY CHECK(id), pos bigint NOT NULL);
INSERT INTO shadow.cut VALUES(true,0);
CREATE TABLE shadow.delta (
  pos bigint PRIMARY KEY, entity text NOT NULL, op text NOT NULL, prior jsonb, current_row jsonb
);
CREATE FUNCTION shadow.capture() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path=pg_catalog AS $$
DECLARE n bigint;
BEGIN
  UPDATE shadow.cut SET pos=pos+1 RETURNING pos INTO STRICT n;
  INSERT INTO shadow.delta VALUES(n,TG_TABLE_SCHEMA||'.'||TG_TABLE_NAME,TG_OP,to_jsonb(OLD),to_jsonb(NEW));
  RETURN NULL;
END $$;
DO $$
DECLARE t record;
BEGIN
  FOR t IN
    SELECT n.nspname AS schemaname, c.relname AS tablename
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname IN ('fs','sink')
      AND c.relkind IN ('r','p')
      AND NOT c.relispartition
  LOOP
    EXECUTE format('CREATE TRIGGER shadow_capture AFTER INSERT OR UPDATE OR DELETE ON %I.%I
                    FOR EACH ROW EXECUTE FUNCTION shadow.capture()',t.schemaname,t.tablename);
  END LOOP;
END $$;
