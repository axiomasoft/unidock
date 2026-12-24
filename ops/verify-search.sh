#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
mkdir -p target
export TMPDIR="$PWD/target" CARGO_TARGET_DIR="$PWD/target"
inputs=$(python3 -B ops/corpus.py prepare)
export FS_FIXTURE="$inputs/common/MIX-XLSX-001.xlsx"
cargo build --offline --locked --workspace
FS_READER_SHA=$(sha256sum target/debug/reader-worker | cut -d' ' -f1)
export FS_READER_SHA
FS_E07_OUTPUT=$(mktemp -d "$PWD/target/e07-XXXXXXXX")
export FS_E07_OUTPUT
echo "$FS_E07_OUTPUT"
ops/cluster.sh cargo test --offline --locked -p fasynthes-fasynthes --test scan -- --nocapture --test-threads=1 "$@" | sed -e 's/[[:space:]]*$//' -e '/^$/d' | tee "$FS_E07_OUTPUT/protocol.txt"
if [[ $# == 0 ]]; then
    python3 -B ops/check-search.py "$FS_E07_OUTPUT"
fi
