#!/bin/bash
# Runs as postgres. Only expose the group socket after the private upgrade commits.
set -euo pipefail
umask 077
export PGHOST=/tmp PGUSER=postgres PGDATA=/var/lib/postgresql/19/docker
chmod 0750 /var/run/postgresql
cd /opt/fs
if [[ ! -s $PGDATA/PG_VERSION ]]; then
    initdb -D "$PGDATA" --encoding=UTF8 --locale-provider=builtin --builtin-locale=PG_UNICODE_FAST --auth-local=peer --auth-host=reject >/dev/null
fi
[[ $(cat "$PGDATA/PG_VERSION") == 19 ]]
cat >"$PGDATA/pg_hba.conf" <<'HBA'
local all postgres peer
local fs coordinator,ingress peer map=app
local all all reject
HBA
# UID 33 in this image maps to www-data. No login from the app as owner.
printf 'app www-data coordinator\napp www-data ingress\n' >"$PGDATA/pg_ident.conf"
opts=(
    -c listen_addresses=
    -c log_min_error_statement=panic
    -c log_parameter_max_length_on_error=0
    -c max_connections=24
    -c io_method=worker
    -c io_min_workers=2
    -c io_max_workers=8
    -c jit=off
    -c default_toast_compression=lz4
    -c wal_compression=zstd
    -c autovacuum_max_parallel_workers=4
    -c max_locks_per_transaction=128
)
pg_ctl -D "$PGDATA" -o "-k /tmp -c unix_socket_permissions=0700 ${opts[*]}" -w start
stop_private() { pg_ctl -D "$PGDATA" -m fast -w stop; }
trap stop_private EXIT
psql -X -v ON_ERROR_STOP=1 -q -d postgres -f database.sql
psql -X -v ON_ERROR_STOP=1 -q -d fs -f install.sql
stop_private
trap - EXIT
exec postgres -D "$PGDATA" -k /var/run/postgresql -c unix_socket_permissions=0770 "${opts[@]}"
