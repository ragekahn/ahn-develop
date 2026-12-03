#!/usr/bin/env bash
# Run stockbot CLI day-trading scheduler on macOS with sleep prevention (caffeinate -i).
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

PYTHON_BIN="$ROOT_DIR/.venv/bin/python"
if [[ ! -x "$PYTHON_BIN" ]]; then
  echo "[error] .venv not found. Run ./scripts/setup_macos.sh first." >&2
  exit 1
fi

if command -v caffeinate >/dev/null 2>&1; then
  exec caffeinate -i "$PYTHON_BIN" "$ROOT_DIR/main_trading.py" --mode daytrade "$@"
else
  exec "$PYTHON_BIN" "$ROOT_DIR/main_trading.py" --mode daytrade "$@"
fi
