#!/usr/bin/env bash
# Called in a subshell. Only this test's container and directory belong to it.
set -euo pipefail
[[ ${TMPDIR:-} == "$PWD"/tmp/fs-*/work ]] || exec python3 -B ops/scratch.py run bash tests/cluster.sh "$@"
umask 077
root=$(mktemp -d "$TMPDIR"/fs-XXXXXXXX)
export FS_SOCKET="$root/ipc"
mkdir "$FS_SOCKET"
echo "lab:x:$(id -u):$(id -g):lab:/tmp:/bin/sh" >"$root/passwd"
cid=
cleanup() {
  if [[ -n "$cid" ]]; then
    docker stop -t 45 "$cid" >/dev/null
    for name in .s.PGSQL.5432 .s.PGSQL.5432.lock; do
      if [[ -e "$FS_SOCKET/$name" ]]; then unlink "$FS_SOCKET/$name"; fi
    done
  fi
  unlink "$root/passwd"
  rmdir "$FS_SOCKET" "$root/full" "$root"
}
trap cleanup EXIT
archive=()
if [[ ${1:-} == --pitr ]]; then
  shift
  archive=(-c archive_mode=on -c 'archive_command=test ! -f /tmp/wal/%f && cp %p /tmp/wal/%f')
fi
cid=$(docker run --pull=never --rm -d --network none --cap-drop=ALL --security-opt=no-new-privileges:true --user "$(id -u):$(id -g)" \
  --mount "type=bind,src=$root/passwd,dst=/etc/passwd,readonly" --mount "type=bind,src=$FS_SOCKET,dst=/ipc" --entrypoint sh postgres:19.0-trixie -ec '
  initdb -D /tmp/p04 -U postgres -A trust --encoding=UTF8 --locale=C >/dev/null
  mkdir /tmp/wal
  exec postgres -D /tmp/p04 -k /ipc -c listen_addresses= -c unix_socket_permissions=0700 -c log_min_error_statement=panic "$@"' -- "${archive[@]}")
if (( ${#archive[@]} )); then export FS_PITR_CID="$cid"; fi
psql_lab() { docker exec -i "$cid" psql -X -q -v ON_ERROR_STOP=1 -h /ipc -U postgres "$@"; }
for _ in {1..100}; do
  if psql_lab -d postgres -c 'SELECT 1' >/dev/null 2>&1; then break; fi
  sleep .1
done
psql_lab -d postgres <tests/bootstrap.sql
cargo run --quiet --locked --offline -p unidock-pg --bin migration-plan | psql_lab -d fs -f -
{ echo 'SET ROLE fs_owner;'; cat migrations/consumer/inbox.sql; echo 'GRANT USAGE ON SCHEMA sink TO consumer; GRANT SELECT,INSERT ON ALL TABLES IN SCHEMA sink TO consumer;'; } | psql_lab -d recipient
{ echo 'SET ROLE fs_coordinator; SET search_path=fs,pg_catalog,pg_temp;'; cat crates/pg/sql/statements.sql; echo "SELECT demand(count(*)=43,'A8') FROM pg_prepared_statements;"; } | psql_lab -d fs -t
psql_lab -d postgres -c "CREATE DATABASE fs_seed TEMPLATE fs"
psql_lab -d postgres -c "CREATE DATABASE recipient_seed TEMPLATE recipient"
psql_lab -d postgres -c 'SHOW server_version' -t
mkdir "$root/full"
export FS_FULL="$root/full"
socket_bind=()
if (( ${#FS_SOCKET} > 90 )); then
  mkdir -p "$PWD/target"
  socket_bind=(--tmpfs /tmp --dir /tmp/unidock-ipc --bind "$FS_SOCKET" /tmp/unidock-ipc --setenv FS_SOCKET /tmp/unidock-ipc --setenv FS_SOCKET_HOST "$FS_SOCKET" --dir /tmp/unidock-target --bind "$PWD/target" /tmp/unidock-target --setenv UNIDOCK_TEST_TMP /tmp/unidock-target)
fi
bwrap --bind / / --dev /dev --proc /proc "${socket_bind[@]}" --size 4096 --tmpfs "$FS_FULL" -- "$@"
