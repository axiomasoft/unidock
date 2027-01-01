#!/usr/bin/env bash
# Run from repository root with python3 -B ops/scratch.py run bash specs/check_document_progress.sh
set -euo pipefail

mkdir "${TMPDIR:?}/progress"
cp specs/core_safety.qnt "$TMPDIR/progress/"
cd "$TMPDIR/progress"
export JAVA_TOOL_OPTIONS="${JAVA_TOOL_OPTIONS:-} -Djava.io.tmpdir=$TMPDIR"

quint typecheck core_safety.qnt
quint test --backend=typescript core_safety.qnt
verify_document_progress() {
    quint verify --backend=tlc --step=documentStep --temporal=EventualDocumentTermination core_safety.qnt
}
verify_document_progress

# Reproduce AUD-0002 on the same transitions. A tool failure or malformed
# mutation must never count as a temporal counterexample.
sed -i 's/transferSnapshotEpoch(r),//' core_safety.qnt
if verify_document_progress >counterexample.log 2>&1; then
    echo 'Document progress unexpectedly passed without epoch transfer' >&2
    exit 1
fi
if ! grep -Eq 'Temporal property .* was violated' counterexample.log || ! grep -q '<Revoke(' counterexample.log; then
    cat counterexample.log >&2
    exit 1
fi
echo 'AUD-0002 reproduced, TLC rejects a missing epoch transfer after revocation'
