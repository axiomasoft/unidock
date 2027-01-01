#!/usr/bin/env bash
# The trial worker and coordinator must advertise the same PDF reader manifest.
set -euo pipefail
cd "$(dirname "$0")/../.."
[[ ${TMPDIR:-} == "$PWD"/tmp/fs-*/work ]] || exec python3 -B ops/scratch.py run bash tests/verify/verify_ocr_layer.sh
export CARGO_TARGET_DIR="$PWD/target"
restore_worker() {
  cargo build --locked --offline -p unidock-reader-worker
}
trap restore_worker EXIT
cargo build --locked --offline -p unidock-reader-worker --features pdf
FS_READER_SHA=$(sha256sum target/debug/reader-worker | cut -d' ' -f1)
export FS_READER_SHA
tests/cluster.sh cargo test --locked --offline -p unidock-cli \
  --features lab,ocr-trial,unidock-reader-api/pdf --test ocr_derivative -- --test-threads=1
