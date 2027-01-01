#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
[[ ${TMPDIR:-} == "$PWD"/tmp/fs-*/work ]] || exec python3 -B ops/scratch.py run bash tests/verify.sh "$@"
umask 077
mkdir -p target
export CARGO_NET_OFFLINE=true CARGO_TARGET_DIR="$PWD/target"
inputs=$(python3 -B -m benchmarks.corpus prepare)
export FS_INPUTS="$inputs"
export FS_FIXTURE="$inputs/common/MIX-XLSX-001.xlsx"
python3 -B -m tests.check_repo
python3 -B -m tests.reject_version
python3 -B -m tools.security.check_spec_sync
sha256sum --quiet -c schemas/SHA256SUMS
rustc -V
cargo -V
cargo fmt --all --check
cargo clippy --locked --offline --workspace --all-targets --all-features -- -D warnings
tests/check-readers.sh
cargo test --offline --locked -p unidock-process -p unidock-model -p unidock-core -p unidock-doc-geom -p unidock-verifier-core -p unidock-pdf-render-worker
cargo test --offline --locked -p unidock-cli --bin unidock
cargo build --locked --offline --workspace
python3 -B -m tools.security.sandbox_cga --require-binary
./tests/verify-database.sh
python3 -B -m unittest discover -s tests -p 'test_*.py'
HTTPS_PROXY=http://127.0.0.1:1 NO_PROXY='' cargo test --offline --locked -p unidock-io --features portal
cargo test --locked --offline -p unidock-readers --features office,pdf --lib --test fuzz_surfaces --test spreadsheet_streaming --test pdf_traps_acceptance
cargo test --locked --offline --release -p unidock-readers --features office --test physical -- --include-ignored
for pkg in unidock-reader-worker unidock-pdf-render-worker; do
    tree=$(cargo tree --locked --offline -p "$pkg" -e normal --prefix none)
    if grep -Eq '^(sqlx|tokio|reqwest|hyper|unidock-(io|pg|core|process))' <<<"$tree"; then
        echo "unexpected dependency of $pkg" >&2
        exit 1
    fi
done
FS_READER_SHA=$(sha256sum target/debug/reader-worker | cut -d' ' -f1)
export FS_READER_SHA
# The injected 32s database delay needs only one pass.
tests/cluster.sh cargo test --locked --offline -p unidock-cli --features lab --test reader_deadline -- --test-threads=1
# One timed writer and a bounded archive. Full 100k sizing is a separate operator drill.
FS_ARCHIVE_SIZE=5000 tests/cluster.sh cargo test --locked --offline -p unidock-cli \
    --features lab --test index_load -- --ignored --nocapture --test-threads=1
for pass in 1 2; do
    echo "P04 pass $pass"
    summary="target/p04-$pass.txt"
    # Retain only aggregate counters and successful test names, including on failure.
    tests/cluster.sh cargo test --locked --offline -p unidock-cli \
        --features lab --test contract --test host_ingest --test corpus --test restart \
        --test access --test billing --test delivery --test epoch_lifecycle --test restore_replica \
        --test index_cut --test ranked_pages --test index_rollback \
        --test rebuild --test queue_durable --test queue_observability -- --nocapture --test-threads=1 |
        awk -v report="$summary" 'BEGIN {printf "" > report}
            {print; fflush()}
            /^test [a-z_]+ \.\.\. (ok|P04 )/ {print > report; fflush(report)}'
    grep -q 'P04 bytes=7051 ' "$summary"
done
cmp target/p04-{1,2}.txt
echo "P04 normalized results match"
tests/verify/verify_ocr_layer.sh
python3 -B ops/scratch.py status
