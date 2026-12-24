#!/bin/bash
set -euo pipefail
export PYTHONDONTWRITEBYTECODE=1
d=$(mktemp -d)
trap 'if test -f "$d/coverage"; then unlink "$d/coverage"; fi; rmdir "$d"' EXIT
(cd materials/agelto && sha256sum --quiet -c SHA256SUMS)
echo "materials OK"
python3 plan/lab/corpus.py "${1:-../../agelto/agelto/resources/corpus/common}"
python3 plan/lab/postgres.py
rustc --edition=2021 --test plan/lab/coverage.rs -o "$d/coverage"
"$d/coverage"
python3 plan/lab/fixtures.py
python3 plan/lab/evaluation.py
python3 plan/lab/evaluation.py materials/agelto
python3 plan/lab/cli_contract.py
python3 plan/lab/cli_contract.py --probe
