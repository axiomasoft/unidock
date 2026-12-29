#!/usr/bin/env bash
# Single-command launcher for unidock Review Studio (local tmp/, loopback API, release GUI).
set -euo pipefail
umask 077

cd "$(dirname "$0")/.."
ROOT="$PWD"

REVIEWER=""
PORT="8765"
CHECK_ONLY=0

while [[ $# -gt 0 ]]; do
    case "$1" in
        --reviewer)
            REVIEWER="${2:-}"
            [[ -n "$REVIEWER" ]] || { echo "error: --reviewer requires a non-empty value" >&2; exit 2; }
            shift 2
            ;;
        --port)
            PORT="${2:-}"
            [[ "$PORT" =~ ^[0-9]+$ ]] && (( PORT > 0 && PORT < 65536 )) || { echo "error: invalid --port: $PORT" >&2; exit 2; }
            shift 2
            ;;
        --check)
            CHECK_ONLY=1
            shift
            ;;
        -h|--help)
            cat <<'EOF'
Usage: ./ops/studio.sh [--reviewer NAME] [--port PORT] [--check]

Starts the neutral loopback Review & Control API (`adapters.host.review`),
waits for readiness on /v1/review/documents, launches the release desktop client
(`apps/client/target/release/unidock-client`), and stops the server cleanly on exit.
All temporary files (including downloaded originals for xdg-open) stay inside local tmp/.
EOF
            exit 0
            ;;
        *)
            echo "error: unknown argument: $1" >&2
            exit 2
            ;;
    esac
done

# Ensure all temp files stay strictly inside local project tmp/ via ops/scratch.py.
ORIG_ARGS=()
[[ -n "$REVIEWER" ]] && ORIG_ARGS+=(--reviewer "$REVIEWER")
ORIG_ARGS+=(--port "$PORT")
(( CHECK_ONLY == 1 )) && ORIG_ARGS+=(--check)
if [[ "${TMPDIR:-}" != "$ROOT"/tmp/fs-*/work ]]; then
    exec python3 -B ops/scratch.py run bash ops/studio.sh "${ORIG_ARGS[@]}"
fi

CLIENT_BIN="$ROOT/apps/client/target/release/unidock-client"

if (( CHECK_ONLY == 1 )); then
    [[ -x "$CLIENT_BIN" ]] || { echo "error: missing release binary: $CLIENT_BIN" >&2; exit 1; }
    command -v xdg-open >/dev/null || { echo "error: xdg-open not found" >&2; exit 1; }
    python3 -B -m benchmarks.corpus prepare >/dev/null
    python3 -B -m adapters.host.review --check
    echo "Studio check OK: binary=$CLIENT_BIN port=$PORT xdg-open=$(command -v xdg-open)"
    exit 0
fi

[[ -x "$CLIENT_BIN" ]] || { echo "error: build release client first (cd apps/client && cargo build --release)" >&2; exit 1; }
python3 -B -m benchmarks.corpus prepare >/dev/null

ORIGINALS_TMP="$TMPDIR/originals"
mkdir -p "$ORIGINALS_TMP"
chmod 700 "$ORIGINALS_TMP"
SERVER_LOG="$TMPDIR/review-server.log"

python3 -B -c "
import socket, sys
s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
try:
    s.bind(('127.0.0.1', int(sys.argv[1])))
except OSError:
    sys.stderr.write(f'error: port {sys.argv[1]} is already in use (close the previous Studio window or pass --port <other>)\n')
    sys.exit(1)
finally:
    s.close()
" "$PORT"

SERVER_PID=""
cleanup() {
    if [[ -n "$SERVER_PID" ]] && kill -0 "$SERVER_PID" 2>/dev/null; then
        kill "$SERVER_PID" 2>/dev/null || true
        wait "$SERVER_PID" 2>/dev/null || true
    fi
}
trap cleanup EXIT INT TERM

python3 -B -m adapters.host.review --host 127.0.0.1 --port "$PORT" >"$SERVER_LOG" 2>&1 &
SERVER_PID=$!

READY=0
for _ in $(seq 1 60); do
    if ! kill -0 "$SERVER_PID" 2>/dev/null; then
        echo "error: review server exited unexpectedly:" >&2
        tail -n 30 "$SERVER_LOG" >&2 || true
        exit 1
    fi
    if python3 -B -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:${PORT}/v1/review/documents', timeout=2).read()" >/dev/null 2>&1; then
        READY=1
        break
    fi
    sleep 0.25
done

if (( READY != 1 )) || ! kill -0 "$SERVER_PID" 2>/dev/null; then
    echo "error: review server did not become ready on http://127.0.0.1:${PORT}/" >&2
    tail -n 30 "$SERVER_LOG" >&2 || true
    exit 1
fi

CLIENT_ARGS=(--api "http://127.0.0.1:${PORT}" --tmp-dir "$ORIGINALS_TMP")
[[ -n "$REVIEWER" ]] && CLIENT_ARGS+=(--reviewer "$REVIEWER")

echo "unidock Studio: http://127.0.0.1:${PORT} (tmp: $ORIGINALS_TMP)"
"$CLIENT_BIN" "${CLIENT_ARGS[@]}"
