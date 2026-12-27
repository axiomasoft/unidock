#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CONTOUR_A_ONLY=0
if [[ "${1:-}" == "--contour-a" ]]; then
  CONTOUR_A_ONLY=1
  shift
fi
ENV_DIR="${1:-$ROOT/target/learning/env}"
if [[ "$CONTOUR_A_ONLY" -eq 1 ]]; then
  REQ_FILE="$ROOT/engines/learning/requirements-contour-a.txt"
else
  REQ_FILE="$ROOT/engines/learning/requirements-cpu.txt"
fi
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
  CONTOUR_A_ONLY="$4"

  NO_TORCH="$TMPDIR/requirements-no-torch.txt"
  grep -vE "^torch==" "$REQ_FILE" > "$NO_TORCH"
  CONSTRAINTS="$TMPDIR/torch-cpu.txt"
  echo "torch==2.6.0+cpu" > "$CONSTRAINTS"

  if command -v uv >/dev/null 2>&1; then
    if [[ ! -x "$ENV_DIR/bin/python" ]]; then
      uv venv --python "$PY_SYS" "$ENV_DIR"
    fi
    if [[ "$CONTOUR_A_ONLY" -eq 0 ]]; then
      # Resolve torch strictly from the PyTorch CPU index first (preventing cross-index confusion).
      uv pip install --python "$ENV_DIR/bin/python" \
        --index-url https://download.pytorch.org/whl/cpu \
        --extra-index-url https://pypi.org/simple \
        --index-strategy first-index \
        "torch==2.6.0+cpu"
    fi
    # Install remaining pinned packages strictly from PyPI with torch constrained to CPU wheel.
    uv pip install --python "$ENV_DIR/bin/python" \
      --index-url https://pypi.org/simple \
      -c "$CONSTRAINTS" \
      -r "$NO_TORCH"
  else
    if [[ ! -x "$ENV_DIR/bin/python" ]]; then
      "$PY_SYS" -m venv "$ENV_DIR"
    fi
    "$ENV_DIR/bin/python" -m pip install --upgrade pip
    if [[ "$CONTOUR_A_ONLY" -eq 0 ]]; then
      "$ENV_DIR/bin/python" -m pip install \
        --index-url https://download.pytorch.org/whl/cpu \
        --extra-index-url https://pypi.org/simple \
        "torch==2.6.0+cpu"
    fi
    "$ENV_DIR/bin/python" -m pip install \
      --index-url https://pypi.org/simple \
      -c "$CONSTRAINTS" \
      -r "$NO_TORCH"
  fi

  if [[ "$CONTOUR_A_ONLY" -eq 0 ]]; then
    TORCH_VER="$("$ENV_DIR/bin/python" -B -c "import torch; print(torch.__version__)")"
    echo "Installed torch: $TORCH_VER"
    if [[ "$TORCH_VER" != "2.6.0+cpu" ]]; then
      echo "ERROR: expected torch 2.6.0+cpu, got $TORCH_VER" >&2
      exit 1
    fi
  fi
' _ "$ENV_DIR" "$REQ_FILE" "$PY_SYS" "$CONTOUR_A_ONLY"

echo "Verifying pinned environment with tools.learning check-env..."
python3 -B -m tools.learning check-env --env-dir "$ENV_DIR"
echo "CPU ML/TSR environment ready: $ENV_DIR"
