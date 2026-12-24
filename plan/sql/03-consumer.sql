-- Граница системы-получателя. Применяется в её БД независимо от fs.
BEGIN;
DO $$
BEGIN
    IF current_setting('server_version_num')::integer / 10000 <> 19 THEN
        RAISE EXCEPTION 'This design targets PostgreSQL 19 only';
    END IF;
END $$;
CREATE SCHEMA consumer_demo;
CREATE TABLE consumer_demo.inbox (
    space text,
    consumer text,
    event_key text,
    outcome text NOT NULL CHECK (outcome IN ('applied','stale','denied')),
    recorded_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (space, consumer, event_key)
);
-- Только для проверки однократного эффекта. У приложения будут свои таблицы.
CREATE TABLE consumer_demo.effect (
    space text,
    consumer text,
    event_key text,
    result_ref text NOT NULL,
    PRIMARY KEY (space, consumer, event_key),
    FOREIGN KEY (space, consumer, event_key) REFERENCES consumer_demo.inbox
);
COMMIT;
