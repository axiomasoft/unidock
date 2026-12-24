#!/bin/bash
# Запуск из корня fasynthes. Требуется локальный Docker с готовым образом.
set -euo pipefail
export PYTHONDONTWRITEBYTECODE=1
lab=plan/lab/p03
corpus=${1:-../../agelto/agelto/resources/corpus/common}
hub=${2:-../agenthub}
d=$(mktemp -d)
trap 'if test -f "$d/ports"; then unlink "$d/ports"; fi; rmdir "$d"' EXIT
rustc -V
rustc +1.99.1 -V
python3 -V
python3 -c 'from importlib.metadata import version;print("jsonschema",version("jsonschema"))'
pdftoppm -v 2>&1 | head -n 1
dpkg-query -W libarchive13t64
docker image inspect postgres:19.0-trixie --format '{{.Id}}'
rustc --edition 2024 --test -D warnings "$lab/ports.rs" -o "$d/ports"
"$d/ports"
python3 "$lab/contracts.py" "$hub"
python3 "$lab/db.py" "$corpus"
python3 "$lab/process.py"
python3 "$lab/restart.py"
python3 "$lab/zip.py"
python3 "$lab/engines.py" "$corpus"
bash "$lab/http.sh"
