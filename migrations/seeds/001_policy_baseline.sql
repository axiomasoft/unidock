-- Idempotent baseline policy version seed (domain-neutral, separate from DDL migrations).
BEGIN;
SET LOCAL ROLE fs_owner;
SET LOCAL search_path = fs, pg_catalog, pg_temp;

INSERT INTO policy_version (spec, config_sha, hook_sha, manifest, activated_by)
VALUES (
    sha256(convert_to('{"mode":"baseline","schema":"policy-baseline/1"}', 'UTF8')),
    sha256(convert_to('{"mode":"baseline","schema":"policy-baseline/1"}', 'UTF8')),
    NULL,
    '{"mode":"baseline","schema":"policy-baseline/1"}'::jsonb,
    'seed'
)
ON CONFLICT (spec) DO NOTHING;

COMMIT;
