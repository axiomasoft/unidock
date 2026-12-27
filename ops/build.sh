#!/usr/bin/env bash
# Build on Linux with the pinned compiler. No source tree or Cargo home goes to Docker.
set -euo pipefail
cd "$(dirname "$0")/.."
[[ ${TMPDIR:-} == "$PWD"/tmp/fs-*/work ]] || exec python3 -B ops/scratch.py run bash ops/build.sh "$@"
[[ $(rustc -V) == "rustc 1.99.1 "* && $(uname -m) == x86_64 ]]
PG_IMAGE_DIGEST="${PG_IMAGE_DIGEST:-sha256:4ea94de574c17f0372722806c949757050fbb1cd7648410fe45d6bba275cc00e}"
docker image inspect postgres:19.0-trixie >/dev/null
if [[ ${FS_VERIFY_PG_DIGEST:-1} != 0 ]]; then
    pg_digests=$(docker image inspect postgres:19.0-trixie --format '{{range .RepoDigests}}{{.}}{{"\n"}}{{end}}')
    grep -Fq "@${PG_IMAGE_DIGEST}" <<<"$pg_digests" || {
        echo "postgres:19.0-trixie RepoDigests mismatch (expected @${PG_IMAGE_DIGEST})" >&2
        exit 1
    }
fi
sha256sum --quiet -c schemas/SHA256SUMS
features=()
case ${FS_PDF_STRUCTURE:-0} in
    0) ;;
    1) features=(--features unidock-reader-worker/pdf) ;;
    *) echo "Invalid FS_PDF_STRUCTURE" >&2; exit 2 ;;
esac
case ${FS_OCR_TRIAL:-0} in
    0) ;;
    1) [[ ${FS_PDF_STRUCTURE:-0} == 1 ]] || { echo "OCR requires PDF" >&2; exit 2; }
       features+=(--features unidock-cli/ocr-trial) ;;
    *) echo "Invalid FS_OCR_TRIAL" >&2; exit 2 ;;
esac
case ${FS_FAULT_INJECTION:-0} in
    0) ;;
    1) features+=(--features unidock-cli/fault-injection) ;;
    *) echo "Invalid FS_FAULT_INJECTION" >&2; exit 2 ;;
esac
if [[ -n ${FS_PDFIUM_STATIC_LIB:-} ]]; then
    [[ -f "$FS_PDFIUM_STATIC_LIB" ]] || { echo "Missing FS_PDFIUM_STATIC_LIB: $FS_PDFIUM_STATIC_LIB" >&2; exit 2; }
    export UNIDOCK_PDFIUM_STATIC_LIB="$FS_PDFIUM_STATIC_LIB"
    features+=(--features unidock-pdf-render-worker/pdfium-static)
fi
cargo build --target-dir target --release --workspace --locked --offline "${features[@]}"
# The outer directory remains private (mktemp). Shipped files must also be
# readable by the unprivileged users in both images under a caller's umask 077.
umask 022
stage=$(mktemp -d "$TMPDIR"/build-XXXXXXXX)
trap 'rm -rf "$stage"' EXIT
mkdir "$stage"/{runtime,private,shared,pg}
chmod 700 "$stage/private"
chmod 750 "$stage/shared"
cp deploy/Dockerfile "$stage/"
install -m644 deploy/start.sh migrations/install/database.sql "$stage/pg/"
target/release/migration-plan >"$stage/pg/install.sql"
for bin in unidock reader-worker pdf-render-worker; do
    install -m755 "target/release/$bin" "$stage/runtime/"
    ldd "target/release/$bin" | awk '/=> not found/{exit 1} {for(i=1;i<=NF;i++) if($i ~ /^\//) print $i}' |
        while read -r lib; do install -D -m755 "$lib" "$stage/runtime/$lib"; done
done
sha256sum target/release/reader-worker | cut -d' ' -f1 >"$stage/runtime/reader.sha"
sha256sum target/release/pdf-render-worker | cut -d' ' -f1 >"$stage/runtime/pdf-render-worker.sha"
while read -r sha schema; do
    [[ "$schema" =~ ^schemas/[a-z0-9/-]+\.json$ && ! -L "$schema" ]]
    install -D -m644 "$schema" "$stage/runtime/$schema"
done <schemas/SHA256SUMS
tag=${FS_IMAGE_TAG:-current}
[[ $tag =~ ^[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}$ ]]
for target in database application; do
    docker build --network none --pull=false --target "$target" -t "unidock/$target:$tag" "$stage"
    docker image inspect "unidock/$target:$tag" --format '{{.Id}}'
done
