#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
mkdir -p target
export TMPDIR="$PWD/target"
python3 -Bm ops.integration.providers -v
python3 -Bm ops.integration.scoring -v
ops/cluster.sh python3 -Bm ops.integration.matrix "$@"
