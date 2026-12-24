SELECT pg_advisory_lock(192001);
SELECT 'CREATE ROLE '||name||' NOLOGIN' FROM unnest(ARRAY['fs_owner','fs_coordinator','fs_ingress','fs_standalone','fs_binding']) name
 WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname=name) \gexec
SELECT 'CREATE ROLE '||name||' LOGIN IN ROLE fs_'||name FROM unnest(ARRAY['coordinator','ingress']) name
 WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname=name) \gexec
SELECT 'CREATE DATABASE fs OWNER fs_owner' WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname='fs') \gexec
REVOKE ALL ON DATABASE fs FROM PUBLIC;
GRANT CONNECT ON DATABASE fs TO coordinator,ingress;
