#!/usr/bin/env bash
# No network or provider. ops/build-pdf.sh --fetch prepares the pinned dependencies once.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
mkdir -p target/e05
export TMPDIR="$PWD/target/e05" CARGO_NET_OFFLINE=true
exec 8>"$TMPDIR/acceptance.lock"
flock -n 8
python3 -B ops/corpus.py prepare >/dev/null
mkdir -p corpus/runs
sha256sum --quiet -c schemas/SHA256SUMS
cmp schemas/v1/transform.json plan/contracts/v1/transform.json
./ops/build-pdf.sh
sha256sum -c target/e05/binaries.sha
(cd target/e05 && python3 -B ../../plan/lab/p031/darkline/fixtures.py)
ops/cluster.sh python3 -Bu ops/pdf/acceptance.py
