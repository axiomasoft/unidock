-- Idempotent D12 extension seed for the standalone estimates domain module.
BEGIN;
SET LOCAL ROLE fs_owner;
SET LOCAL search_path = fs, pg_catalog, pg_temp;

INSERT INTO lib_handler (spec, family, version, kind, manifest, status)
VALUES (
    sha256(convert_to('["d12-ext/1","estimates_domain","1","domain_module","estimates_d12_v2","estimate_result_v1",{"domain":"estimates","narrowing_only":true}]', 'UTF8')),
    'estimates_domain',
    '1',
    'profile',
    '{"domain":"estimates","narrowing_only":true}'::jsonb,
    'enabled'
)
ON CONFLICT (spec) DO NOTHING;

INSERT INTO pol_extension_registration (spec, family, version, kind, rules_version, result_schema, narrowing_only, registered_by)
VALUES (
    sha256(convert_to('["d12-ext/1","estimates_domain","1","domain_module","estimates_d12_v2","estimate_result_v1",{"domain":"estimates","narrowing_only":true}]', 'UTF8')),
    'estimates_domain',
    '1',
    'domain_module',
    'estimates_d12_v2',
    'estimate_result_v1',
    true,
    'seed'
)
ON CONFLICT (spec) DO NOTHING;

COMMIT;
