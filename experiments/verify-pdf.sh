#!/usr/bin/env bash
# No network or provider. experiments/build-pdf.sh --fetch prepares the pinned dependencies once.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
[[ ${TMPDIR:-} == "$PWD"/tmp/fs-*/work ]] || exec python3 -B ops/scratch.py run bash experiments/verify-pdf.sh "$@"
mkdir -p target/e05
export CARGO_NET_OFFLINE=true
exec 8>"$PWD/target/e05/acceptance.lock"
flock -n 8
python3 -B -m benchmarks.corpus prepare >/dev/null
mkdir -p corpus/runs
sha256sum --quiet -c schemas/SHA256SUMS
cmp schemas/v1/transform.json plan/contracts/v1/transform.json
./experiments/build-pdf.sh
sha256sum -c target/e05/binaries.sha
(cd target/e05 && python3 -B ../../plan/lab/p031/darkline/fixtures.py)
tests/cluster.sh python3 -Bu experiments/pdf/acceptance.py
