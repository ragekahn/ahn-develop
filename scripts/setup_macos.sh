#!/usr/bin/env bash
# macOS initial environment setup for ahn-develop (stockbot + llm_app + ego_agent).
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

WITH_HERMES=0
SKIP_TESTS=0
for arg in "$@"; do
  case "$arg" in
    --with-hermes) WITH_HERMES=1 ;;
    --skip-tests)  SKIP_TESTS=1 ;;
    -h|--help)
      echo "Usage: ./scripts/setup_macos.sh [--with-hermes] [--skip-tests]"
      exit 0
      ;;
  esac
done

echo "[setup] Project root: $ROOT_DIR"

if [[ ! -d ".venv" ]]; then
  if command -v uv >/dev/null 2>&1; then
    if [[ -n "${PYTHON_BIN:-}" ]]; then
      echo "[setup] Creating .venv with uv ($PYTHON_BIN)..."
      uv venv --python "$PYTHON_BIN" .venv
    else
      echo "[setup] Creating .venv with uv..."
      uv venv .venv
    fi
  else
    PY="${PYTHON_BIN:-python3}"
    echo "[setup] Creating .venv with $PY..."
    "$PY" -m venv .venv
  fi
else
  echo "[setup] Reusing existing .venv"
fi

echo "[setup] Installing dependencies from requirements.txt..."
if command -v uv >/dev/null 2>&1; then
  uv pip install --python .venv/bin/python -r requirements.txt
else
  .venv/bin/python -m pip install --upgrade pip
  .venv/bin/python -m pip install -r requirements.txt
fi

if [[ ! -f ".env" ]]; then
  cp .env.example .env
  echo "[setup] Created .env from .env.example (API 키를 입력해 주세요)"
else
  echo "[setup] .env already exists (keeping existing configuration)"
fi

if [[ "$WITH_HERMES" -eq 1 ]]; then
  mkdir -p "$HOME/.hermes/skills/stockbot"
  cp "$ROOT_DIR/hermes/stockbot/SKILL.md" "$HOME/.hermes/skills/stockbot/SKILL.md"
  echo "[setup] Installed Hermes skill -> $HOME/.hermes/skills/stockbot/SKILL.md"
fi

if [[ "$SKIP_TESTS" -eq 0 ]]; then
  echo "[setup] Running pytest verification..."
  .venv/bin/python -m pytest -q
fi

echo "[setup] Done! Run dashboard with: ./scripts/run_dashboard_macos.sh --broker kis --auto-start"
