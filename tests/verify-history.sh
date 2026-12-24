#!/usr/bin/env bash
# P04 expects the original manifest and gzip together. Do not copy gold data to unpacked/.
set -euo pipefail
cd "$(dirname "$0")/.."
[[ ${TMPDIR:-} == "$PWD"/tmp/fs-*/work ]] || exec python3 -B ops/scratch.py run bash tests/verify-history.sh "$@"
umask 077
python3 -B -m tests.check_decisions
python3 -B plan/lab/p03/verify.py
(cd materials/agelto && sha256sum --quiet -c SHA256SUMS)
python3 -B - <<'PY'
import subprocess
import tempfile
from pathlib import Path

from benchmarks import corpus

_, files = corpus.scan(corpus.ARCHIVE, True)
with tempfile.TemporaryDirectory() as trial:
    common = Path(trial)
    (common / "sources").mkdir()
    for path in ("evaluator/common/manifest.json", "inputs/common/sources/MIX-XLSX-001.xlsx.gz"):
        (common / path.split("/", 2)[2]).write_bytes(files[path])
    subprocess.run(["bash", "plan/lab/p04/run.sh", common], check=True)
PY
