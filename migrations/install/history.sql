-- Only the isolated installer has DDL privileges. The coordinator can verify history.
BEGIN;
SET LOCAL search_path = pg_catalog;
SELECT pg_advisory_xact_lock(192002);
CREATE SCHEMA IF NOT EXISTS install;
CREATE TABLE IF NOT EXISTS install.history (
    version integer PRIMARY KEY,
    sha text NOT NULL
);
GRANT USAGE ON SCHEMA install TO coordinator;
GRANT SELECT ON install.history TO coordinator;

CREATE TEMP TABLE expected_migration (
    version integer PRIMARY KEY,
    filename text NOT NULL,
    sha text NOT NULL
) ON COMMIT DROP;
