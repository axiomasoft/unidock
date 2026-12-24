#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
mkdir -p target
export TMPDIR="$PWD/target" CARGO_TARGET_DIR="$PWD/target"
inputs=$(python3 -B ops/corpus.py prepare)
export FS_FIXTURE="$inputs/common/MIX-XLSX-001.xlsx"
HTTPS_PROXY=http://127.0.0.1:1 NO_PROXY='' cargo test --offline --locked -p fasynthes-io --features portal
cargo build --offline --locked --workspace
FS_READER_SHA=$(sha256sum target/debug/reader-worker | cut -d' ' -f1)
export FS_READER_SHA
ops/cluster.sh bash -ec 'export FS_SINK_SOCKET="$FS_SOCKET"; exec ops/cluster.sh "$@"' -- \
  cargo test --offline --locked -p fasynthes-fasynthes --features lab --test review --test delivery --test host_ingest --test billing -- --nocapture --test-threads=1
