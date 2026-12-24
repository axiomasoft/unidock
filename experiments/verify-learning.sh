#!/usr/bin/env bash
# Explicit synthetic-only trial. No implicit downloads or installation in the host interpreter.
set -euo pipefail
cd "$(dirname "$0")/.."
[[ ${TMPDIR:-} == "$PWD"/tmp/fs-*/work ]] || exec python3 -B ops/scratch.py run bash experiments/verify-learning.sh "$@"
umask 077
mkdir -p target/08
if [[ ${1:-} == --fetch ]]; then
    uv venv --python /usr/bin/python3 --allow-existing target/08/env
    uv pip sync --python target/08/env/bin/python experiments/learning/requirements.txt
    if [[ ! -d target/08/tesstrain ]]; then
        git clone --no-checkout https://github.com/tesseract-ocr/tesstrain.git target/08/tesstrain
        git -C target/08/tesstrain checkout --detach 405346a3a67d8e4e049341d1da6a4b752e0b8351
    fi
fi
test "$(git -C target/08/tesstrain rev-parse HEAD)" = 405346a3a67d8e4e049341d1da6a4b752e0b8351
uv pip freeze --python target/08/env/bin/python | cmp experiments/learning/requirements.txt -
python3 -Bm unittest experiments.learning.test_learning tests.migration.test_recovery
python3 -Bum experiments.learning.trial
