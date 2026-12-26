#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
ENV_DIR="${1:-$ROOT/target/learning/env}"
REQ_FILE="$ROOT/engines/learning/requirements-cpu.txt"
PY_SYS="/usr/bin/python3"

if [[ ! -f "$REQ_FILE" ]]; then
  echo "ERROR: missing requirements file: $REQ_FILE" >&2
  exit 1
fi
if [[ ! -x "$PY_SYS" ]]; then
  PY_SYS="$(command -v python3)"
fi

mkdir -p "$(dirname "$ENV_DIR")"

python3 -B "$ROOT/ops/scratch.py" run bash -euo pipefail -c '
  ENV_DIR="$1"
  REQ_FILE="$2"
  PY_SYS="$3"

  NO_TORCH="$TMPDIR/requirements-no-torch.txt"
  grep -vE "^torch==" "$REQ_FILE" > "$NO_TORCH"
  CONSTRAINTS="$TMPDIR/torch-cpu.txt"
  echo "torch==2.6.0+cpu" > "$CONSTRAINTS"

  if command -v uv >/dev/null 2>&1; then
    if [[ ! -x "$ENV_DIR/bin/python" ]]; then
      uv venv --python "$PY_SYS" "$ENV_DIR"
    fi
    # Keep torch pinned to CPU wheel in the same constraint set so transitive deps never pull CUDA.
    uv pip install --python "$ENV_DIR/bin/python" \
      --index-url https://download.pytorch.org/whl/cpu \
      --extra-index-url https://pypi.org/simple \
      --index-strategy unsafe-best-match \
      "torch==2.6.0+cpu"
    uv pip install --python "$ENV_DIR/bin/python" \
      --extra-index-url https://download.pytorch.org/whl/cpu \
      --index-strategy unsafe-best-match \
      -c "$CONSTRAINTS" \
      -r "$NO_TORCH"
  else
    if [[ ! -x "$ENV_DIR/bin/python" ]]; then
      "$PY_SYS" -m venv "$ENV_DIR"
    fi
    "$ENV_DIR/bin/python" -m pip install --upgrade pip
    "$ENV_DIR/bin/python" -m pip install \
      --index-url https://download.pytorch.org/whl/cpu \
      --extra-index-url https://pypi.org/simple \
      "torch==2.6.0+cpu"
    "$ENV_DIR/bin/python" -m pip install \
      --extra-index-url https://download.pytorch.org/whl/cpu \
      -c "$CONSTRAINTS" \
      -r "$NO_TORCH"
  fi

  TORCH_VER="$("$ENV_DIR/bin/python" -B -c "import torch; print(torch.__version__)")"
  echo "Installed torch: $TORCH_VER"
  if [[ "$TORCH_VER" != "2.6.0+cpu" ]]; then
    echo "ERROR: expected torch 2.6.0+cpu, got $TORCH_VER" >&2
    exit 1
  fi
' _ "$ENV_DIR" "$REQ_FILE" "$PY_SYS"

echo "Verifying pinned environment with tools.learning check-env..."
python3 -B -m tools.learning check-env --env-dir "$ENV_DIR"
echo "CPU ML/TSR environment ready: $ENV_DIR"
