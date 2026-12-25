-- Idempotent D12 extension seed for the composite procurement reconciliation module.
BEGIN;
SET LOCAL ROLE fs_owner;
SET LOCAL search_path = fs, pg_catalog, pg_temp;

INSERT INTO lib_handler (spec, family, version, kind, manifest, status)
VALUES (
    sha256(convert_to('["d12-ext/1","procurement_reconcile","2","domain_module","reconcile_v2","procurement_reconcile_v2",{"domain":"procurement_reconcile","narrowing_only":true,"allow_corpus_scan":false}]', 'UTF8')),
    'procurement_reconcile',
    '2',
    'profile',
    '{"domain":"procurement_reconcile","narrowing_only":true,"allow_corpus_scan":false}'::jsonb,
    'enabled'
)
ON CONFLICT (spec) DO NOTHING;

INSERT INTO pol_extension_registration (spec, family, version, kind, rules_version, result_schema, narrowing_only, registered_by)
VALUES (
    sha256(convert_to('["d12-ext/1","procurement_reconcile","2","domain_module","reconcile_v2","procurement_reconcile_v2",{"domain":"procurement_reconcile","narrowing_only":true,"allow_corpus_scan":false}]', 'UTF8')),
    'procurement_reconcile',
    '2',
    'domain_module',
    'reconcile_v2',
    'procurement_reconcile_v2',
    true,
    'seed'
)
ON CONFLICT (spec) DO NOTHING;

COMMIT;
