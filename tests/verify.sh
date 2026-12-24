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
GIT_CEILING_DIRECTORIES="$TMPDIR" python3 plan/lab/p03/verify.py
python3 -m tests.check_decisions
python3 -m tests.reject_version
sha256sum --quiet -c schemas/SHA256SUMS
rustc -V
cargo -V
cargo fmt --all --check
cargo clippy --locked --offline --workspace --all-targets --all-features -- -D warnings
tests/check-readers.sh
cargo test --offline --locked -p fasynthes-core
cargo test --offline --locked -p fasynthes-fasynthes --bin fasynthes
./tests/verify-database.sh
python3 -B -m unittest discover -s tests -p 'test_*.py'
HTTPS_PROXY=http://127.0.0.1:1 NO_PROXY='' cargo test --offline --locked -p fasynthes-io --features portal
cargo test --locked --offline -p fasynthes-readers --features office,pdf --lib
cargo test --locked --offline --release -p fasynthes-readers --features office --test physical -- --include-ignored
cargo build --locked --offline --workspace
tree=$(cargo tree --locked --offline -p fasynthes-reader-worker -e normal --prefix none)
if grep -Eq '^(sqlx|tokio|reqwest|hyper|fasynthes-(io|pg|core|process))' <<<"$tree"; then
    echo 'unexpected dependency of reader-worker' >&2
    exit 1
fi
grep -E '^(fasynthes-|zip |quick-xml |seccompiler )' <<<"$tree" | sort -u
FS_READER_SHA=$(sha256sum target/debug/reader-worker | cut -d' ' -f1)
export FS_READER_SHA
for pass in 1 2; do
    echo "P04 pass $pass"
    summary="target/p04-$pass.txt"
    # Retain only aggregate counters and successful test names, including on failure.
    tests/cluster.sh cargo test --locked --offline -p fasynthes-fasynthes \
        --features lab --test contract --test host_ingest --test corpus --test restart \
        --test access --test billing --test delivery -- --nocapture --test-threads=1 |
        awk -v report="$summary" 'BEGIN {printf "" > report}
            {print; fflush()}
            /^test [a-z_]+ \.\.\. (ok|P04 )/ {print > report; fflush(report)}'
    grep -q 'P04 bytes=7051 ' "$summary"
done
cmp target/p04-{1,2}.txt
echo "P04 normalized results match"
python3 -B ops/scratch.py status
