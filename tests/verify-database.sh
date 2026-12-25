#!/usr/bin/env bash
# Run only inside a fresh, isolated cluster, never against a caller's database.
set -euo pipefail
cd "$(dirname "$0")/.."
[[ ${TMPDIR:-} == "$PWD"/tmp/fs-*/work ]] || exec python3 -B ops/scratch.py run bash tests/verify-database.sh "$@"
umask 077
mkdir -p target
exec tests/cluster.sh python3 -B -m tests.unit.test_installation
