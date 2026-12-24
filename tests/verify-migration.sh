#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
[[ ${TMPDIR:-} == "$PWD"/tmp/fs-*/work ]] || exec python3 -B ops/scratch.py run bash tests/verify-migration.sh "$@"
umask 077
mkdir -p target/08
export CARGO_TARGET_DIR="$PWD/target"
inputs=$(python3 -B -m benchmarks.corpus prepare)
export FS_FIXTURE="$inputs/common/MIX-XLSX-001.xlsx"
cargo build --offline --locked --workspace
FS_READER_SHA=$(sha256sum target/debug/reader-worker | cut -d' ' -f1)
export FS_READER_SHA
tests/cluster.sh --pitr python3 -Bu -m tests.migration.drill
