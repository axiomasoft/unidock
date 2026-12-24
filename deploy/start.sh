#!/bin/bash
# Runs as postgres. Only expose the group socket after the private upgrade commits.
set -euo pipefail
umask 077
export PGHOST=/tmp PGUSER=postgres PGDATA=/var/lib/postgresql/19/docker
chmod 0750 /var/run/postgresql
cd /opt/fs
if [[ ! -s $PGDATA/PG_VERSION ]]; then
    initdb -D "$PGDATA" --encoding=UTF8 --locale=C --auth-local=peer --auth-host=reject >/dev/null
fi
[[ $(cat "$PGDATA/PG_VERSION") == 19 ]]
cat >"$PGDATA/pg_hba.conf" <<'HBA'
local all postgres peer
local fs coordinator,ingress peer map=app
local all all reject
HBA
# UID 33 in this image maps to www-data. No login from the app as owner.
printf 'app www-data coordinator\napp www-data ingress\n' >"$PGDATA/pg_ident.conf"
opts="-c listen_addresses= -c log_min_error_statement=panic -c log_parameter_max_length_on_error=0 -c max_connections=24"
pg_ctl -D "$PGDATA" -o "-k /tmp -c unix_socket_permissions=0700 $opts" -w start
stop_private() { pg_ctl -D "$PGDATA" -m fast -w stop; }
trap stop_private EXIT
psql -X -v ON_ERROR_STOP=1 -q -d postgres <<'SQL'
SELECT pg_advisory_lock(192001);
SELECT 'CREATE ROLE '||name||' NOLOGIN' FROM unnest(ARRAY['fs_owner','fs_coordinator','fs_ingress','fs_standalone','fs_binding']) name
 WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname=name) \gexec
SELECT 'CREATE ROLE '||name||' LOGIN IN ROLE fs_'||name FROM unnest(ARRAY['coordinator','ingress']) name
 WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname=name) \gexec
SELECT 'CREATE DATABASE fs OWNER fs_owner' WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname='fs') \gexec
REVOKE ALL ON DATABASE fs FROM PUBLIC;
GRANT CONNECT ON DATABASE fs TO coordinator,ingress;
SQL
{
    migrations=([0-9][0-9][0-9]_*.sql)
    echo "BEGIN; SET LOCAL fs.migration_count='${#migrations[@]}';"
    cat <<'SQL'
SELECT pg_advisory_xact_lock(192002);
CREATE SCHEMA IF NOT EXISTS install;
CREATE TABLE IF NOT EXISTS install.history(version int PRIMARY KEY, sha text NOT NULL);
GRANT USAGE ON SCHEMA install TO coordinator;
GRANT SELECT ON install.history TO coordinator;
DO $$ BEGIN
 IF EXISTS(SELECT FROM install.history WHERE version NOT BETWEEN 1 AND current_setting('fs.migration_count')::int)
 OR (SELECT count(*)<>coalesce(max(version),0) FROM install.history)
 THEN RAISE EXCEPTION 'incompatible migration history'; END IF;
END $$;
SQL
    n=0
    for sql in "${migrations[@]}"; do
        ((++n))
        [[ $((10#${sql:0:3})) == "$n" ]]
        sum=$(sha256sum "$sql" | cut -d' ' -f1)
        echo "SELECT EXISTS(SELECT FROM install.history WHERE version=$n AND sha='$sum') AS applied \gset"
        echo '\if :applied'
        echo '\else'
        echo "INSERT INTO install.history VALUES ($n,'$sum'); SET LOCAL ROLE fs_owner;"
        # Remove only the outer transaction. Reset the search path between scripts.
        sed '/^BEGIN;$/d; /^COMMIT;$/d' "$sql"
        echo 'RESET ROLE; SET LOCAL search_path=pg_catalog;'
        echo '\endif'
    done
    cat roles.sql
    echo 'COMMIT;'
} > /tmp/install.sql
psql -X -v ON_ERROR_STOP=1 -q -d fs -f /tmp/install.sql
stop_private
trap - EXIT
exec postgres -D "$PGDATA" -k /var/run/postgresql -c unix_socket_permissions=0770 $opts
