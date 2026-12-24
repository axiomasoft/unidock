#!/usr/bin/env bash
# Run only inside a fresh, isolated cluster, never against a caller's database.
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
mkdir -p target
exec ops/cluster.sh python3 -B ops/test_installation.py
