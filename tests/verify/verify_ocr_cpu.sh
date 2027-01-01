#!/usr/bin/env bash
# Run only the trial sidecar on an unused project. Never feed user documents.
set -euo pipefail
cd "$(dirname "$0")/../.."
[[ ${TMPDIR:-} == "$PWD"/tmp/fs-*/work ]] || exec python3 -B ops/scratch.py run bash tests/verify/verify_ocr_cpu.sh
project="ocr-test-$(python3 -B -c 'import secrets; print(secrets.token_hex(8))')"
compose=(docker compose --env-file deploy/profiles/cpu-ocr-local.env -p "$project"
         -f deploy/compose.yaml -f deploy/profiles/cpu-ocr-local.yaml)
trap '"${compose[@]}" down -v' EXIT
"${compose[@]}" up --no-deps -d --wait --wait-timeout 105 ocr-cpu
"${compose[@]}" exec -T ocr-cpu python3 -B -m engines.tesseract.probe

# Exercise the exact launch path with a test executable replacing Tesseract
# in a second disposable container. No service is started with this override.
cc -Wall -Wextra -Werror -x c -o "$TMPDIR/deny" - <<'C'
#include <sys/socket.h>
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <unistd.h>
int main(void) {
    if (open("/etc/passwd", O_RDONLY) >= 0 || errno != EACCES) return 1;
    if (socket(AF_UNIX, SOCK_STREAM, 0) >= 0 || errno != EPERM) return 2;
    if (fork() >= 0 || errno != EPERM) return 3;
    puts("isolated");
    return 0;
}
C
chmod 0555 "$TMPDIR/deny"
"${compose[@]}" run --rm --no-deps -T --entrypoint python3 \
    -v "$TMPDIR/deny:/opt/unidock/target/models/tess/usr/bin/tesseract:ro" ocr-cpu -B - <<'PY'
from adapters.ocr.engines import worker
from adapters.wire import require

out = worker.run("isolation_probe", ["/tesseract"], tess_lang="rus")
require(out.strip() == b"isolated", "sandbox check failed")
PY
