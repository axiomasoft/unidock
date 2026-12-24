#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
[[ ${TMPDIR:-} == "$PWD"/tmp/fs-*/work ]] || exec python3 -B ops/scratch.py run bash tests/verify-integration.sh "$@"
umask 077
mkdir -p target
export CARGO_TARGET_DIR="$PWD/target"
inputs=$(python3 -B -m benchmarks.corpus prepare)
export FS_FIXTURE="$inputs/common/MIX-XLSX-001.xlsx"
HTTPS_PROXY=http://127.0.0.1:1 NO_PROXY='' cargo test --offline --locked -p fasynthes-io --features portal
cargo build --offline --locked --workspace
FS_READER_SHA=$(sha256sum target/debug/reader-worker | cut -d' ' -f1)
export FS_READER_SHA
tests/cluster.sh bash -ec 'export FS_SINK_SOCKET="$FS_SOCKET"; exec tests/cluster.sh "$@"' -- \
  cargo test --offline --locked -p fasynthes-fasynthes --features lab --test review --test delivery --test host_ingest --test billing -- --nocapture --test-threads=1
