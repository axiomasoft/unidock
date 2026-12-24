#!/usr/bin/env bash
set -euo pipefail
export PYTHONDONTWRITEBYTECODE=1
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
python3 -V
python3 -c 'from importlib.metadata import version;print("jsonschema",version("jsonschema"))'
rustc --version
docker image inspect postgres:19.0-trixie --format '{{.Id}}'
python3 -B plan/lab/p04/check_contracts.py
python3 -B - "${1:-../../agelto/agelto/resources/corpus/common}" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0,'plan/lab/p03')
from db import book,check
sha,n,_=book(Path(sys.argv[1]))
check((sha,n),("8601f359eee37c8749abb9d19e8aabe9fcf7de23306dfa4ceb5bcf6cd16134f6",7051))
print('MIX-XLSX-001 SHA, length 7051, D3/E3/F3 OK')
PY
rustc --edition 2024 --test plan/lab/p03/ports.rs -o "$tmp/ports"
"$tmp/ports" --test-threads=1 | sed 's/; finished in .*//'
python3 -B plan/lab/p04/check_pg.py
bash plan/lab/p03/diagrams.sh | sed '/^added .*packages in /d; /^$/d'
