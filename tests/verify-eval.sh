#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
[[ ${TMPDIR:-} == "$PWD"/tmp/fs-*/work ]] || exec python3 -B ops/scratch.py run bash tests/verify-eval.sh "$@"
umask 077
mkdir -p target
python3 -Bm tests.integration.providers -v
python3 -Bm tests.integration.scoring -v
tests/cluster.sh python3 -Bm tests.integration.matrix "$@"
