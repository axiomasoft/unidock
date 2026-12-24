#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
mkdir -p target
export TMPDIR="$PWD/target" CARGO_TARGET_DIR="$PWD/target"
inputs=$(python3 -B ops/corpus.py prepare)
export FS_FIXTURE="$inputs/common/MIX-XLSX-001.xlsx"
cargo build --release --locked --offline --workspace
FS_READER_SHA=$(sha256sum target/release/reader-worker | cut -d' ' -f1)
export FS_READER_SHA
getconf CLK_TCK
ops/cluster.sh cargo test --release --offline --locked -p fasynthes-fasynthes --test storage -- --ignored --nocapture
pdfinfo target/e04.pdf | grep -E '^Pages:[[:space:]]+500$'
