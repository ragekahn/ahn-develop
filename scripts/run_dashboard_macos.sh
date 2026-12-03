#!/usr/bin/env bash
# Run stockbot dashboard on macOS with sleep prevention (caffeinate -i).
# Pass --open to automatically open the dashboard URL in ego lite (default) or macOS default browser.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

PYTHON_BIN="$ROOT_DIR/.venv/bin/python"
if [[ ! -x "$PYTHON_BIN" ]]; then
  echo "[error] .venv not found. Run ./scripts/setup_macos.sh first." >&2
  exit 1
fi

OPEN_BROWSER=0
HOST="127.0.0.1"
PORT="8501"
PASS_ARGS=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    --open)
      OPEN_BROWSER=1
      shift
      ;;
    --host)
      HOST="$2"
      PASS_ARGS+=("$1" "$2")
      shift 2
      ;;
    --port)
      PORT="$2"
      PASS_ARGS+=("$1" "$2")
      shift 2
      ;;
    *)
      PASS_ARGS+=("$1")
      shift
      ;;
  esac
done

open_in_ego() {
  local url="http://${HOST}:${PORT}"
  sleep 1.5
  if [[ -d "/Applications/ego lite.app" ]]; then
    open -a "/Applications/ego lite.app" "$url" >/dev/null 2>&1 || true
  elif [[ -d "$HOME/Applications/ego lite.app" ]]; then
    open -a "$HOME/Applications/ego lite.app" "$url" >/dev/null 2>&1 || true
  else
    open "$url" >/dev/null 2>&1 || true
  fi
}

if [[ "$OPEN_BROWSER" -eq 1 ]]; then
  open_in_ego &
fi

if command -v caffeinate >/dev/null 2>&1; then
  exec caffeinate -i "$PYTHON_BIN" -m stockbot.dashboard "${PASS_ARGS[@]}"
else
  exec "$PYTHON_BIN" -m stockbot.dashboard "${PASS_ARGS[@]}"
fi
