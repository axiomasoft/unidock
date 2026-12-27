#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
[[ ${TMPDIR:-} == "$PWD"/tmp/fs-*/work ]] || exec python3 -B ops/scratch.py run bash tests/verify-storage.sh "$@"
umask 077
mkdir -p target
export CARGO_TARGET_DIR="$PWD/target"
inputs=$(python3 -B -m benchmarks.corpus prepare)
export FS_FIXTURE="$inputs/common/MIX-XLSX-001.xlsx"
cargo build --release --locked --offline --workspace
FS_READER_SHA=$(sha256sum target/release/reader-worker | cut -d' ' -f1)
export FS_READER_SHA
getconf CLK_TCK
tests/cluster.sh cargo test --release --offline --locked -p unidock-cli --test storage -- --ignored --nocapture
python3 -B -c 'from adapters.ocr.engines.worker import call_render_worker; meta, _ = call_render_worker({"op": "inventory"}, pdf_path="target/e04.pdf"); assert meta["pages"] == 500, meta'
