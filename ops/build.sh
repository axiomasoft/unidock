#!/usr/bin/env bash
# Build on Linux with the pinned compiler. No source tree or Cargo home goes to Docker.
set -euo pipefail
cd "$(dirname "$0")/.."
[[ $(rustc -V) == "rustc 1.99.1 "* && $(uname -m) == x86_64 ]]
docker image inspect postgres:19.0-trixie >/dev/null
sha256sum --quiet -c schemas/SHA256SUMS
cargo build --target-dir target --release --workspace --locked --offline
stage=$(mktemp -d target/build-XXXXXXXX)
trap 'rm -rf "$stage"' EXIT
mkdir "$stage"/{runtime,private,shared,pg}
chmod 700 "$stage/private"
chmod 750 "$stage/shared"
cp deploy/Dockerfile "$stage/"
cp deploy/start.sh ops/roles.sql migrations/pg19/[0-9][0-9][0-9]_*.sql "$stage/pg/"
for bin in fasynthes reader-worker; do
    cp "target/release/$bin" "$stage/runtime/"
    ldd "target/release/$bin" | awk '/=> not found/{exit 1} {for(i=1;i<=NF;i++) if($i ~ /^\//) print $i}' |
        while read -r lib; do install -D -m755 "$lib" "$stage/runtime/$lib"; done
done
sha256sum target/release/reader-worker | cut -d' ' -f1 >"$stage/runtime/reader.sha"
while read -r sha schema; do
    [[ "$schema" =~ ^(schemas|adapters/host)/[a-z0-9/-]+\.json$ && ! -L "$schema" ]]
    install -D -m644 "$schema" "$stage/runtime/$schema"
done <schemas/SHA256SUMS
for target in database application; do
    docker build --network none --pull=false --target "$target" -t "fasynthes/$target:0.7.0" "$stage"
    docker image inspect "fasynthes/$target:0.7.0" --format '{{.Id}}'
done
