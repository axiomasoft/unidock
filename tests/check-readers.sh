#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
[[ ${TMPDIR:-} == "$PWD"/tmp/fs-*/work ]] || exec python3 -B ops/scratch.py run bash tests/check-readers.sh "$@"
mkdir -p target
for features in '' xlsx pdf office office,pdf; do
    cargo build --locked --offline --target-dir target -p unidock-reader-worker --no-default-features --features "$features"
    (cd target && ./debug/reader-worker describe) | python3 -B -c '
import hashlib,json,sys
m=json.load(sys.stdin)
assert m["abi"] == 1 and not m["network"]
assert m["binary_sha"] == hashlib.sha256(open("target/debug/reader-worker","rb").read()).hexdigest()
assert len(set(m["handlers"]))==len(m["handlers"])
assert set(m["formats"]) == set({"":[],"pdf":[],"xlsx":["xlsx","xlsm"],"office":"xlsx xlsm xlsb ods docx doc xls txt xml rtf gsfx".split(),"office,pdf":"xlsx xlsm xlsb ods docx doc xls txt xml rtf gsfx pdf".split()}[sys.argv[1]])
assert all(set(v).issubset(m["handlers"]) for v in m["requires"].values())
print("registry",sys.argv[1] or "empty",m["formats"])' "$features"
done
cargo build --offline --locked --target-dir target --workspace
